"""Additive migration: ``openbb_snaptrade_cache`` source-mirror DDL (#1550).

DRY RUN by default. Creates the provider-faithful, append-only SnapTrade source
mirror designed in ``specs/gh-1540-m1-offline-contract/data-model.md`` (PRD 13.3)
with ``CREATE TABLE IF NOT EXISTS`` plus guard triggers; it never alters or drops
anything and refuses every target except ``openbb_snaptrade_cache``.

Owner commands (the schema must already exist and the account needs CREATE,
INDEX, REFERENCES and TRIGGER on it; set the ``PDP_MIRROR_DB_*`` variables)::

    # 1. dry run: print the DDL and the target, connect to nothing
    python -m portfolio_utils.snaptrade_cache.migrate_source_mirror

    # 2. apply (asks to retype the database name unless --yes is given)
    python -m portfolio_utils.snaptrade_cache.migrate_source_mirror --apply

    # print (never execute) the GRANT text: phase 1 before --apply, phase 2 after
    python -m portfolio_utils.snaptrade_cache.migrate_source_mirror --emit-grants=roles
    python -m portfolio_utils.snaptrade_cache.migrate_source_mirror --emit-grants=tables

The triggers' definer is the applying account; phase 2 gives ``pdp_migrator``
SELECT on the columns the insert/commit-path trigger bodies read.

Connection settings come only from ``PDP_MIRROR_DB_HOST/PORT/USER/PASSWORD/NAME``,
plus ``PDP_MIRROR_DB_TLS`` (``required`` by default; ``verify`` with
``PDP_MIRROR_DB_TLS_CA``; ``disabled`` only for a loopback host; #1610).
There is no fallback to ``DB_NAME``, ``MYSQL_*``, ``user_settings.json`` or the
fmp_cached configuration, and this package never imports ``openbb_fmp_cached``.
After connecting, ``SELECT DATABASE()`` must equal the target. Output carries
database and table names only, never host, user or password.
"""

# CLI: prints are its output (DDL, names and counts only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..db_tls import tls_kwargs_from_env
from ..portfolio_db import _migrate

TARGET_DATABASE = "openbb_snaptrade_cache"
MIGRATION_VERSION = "source_mirror_001"
FORBIDDEN_TARGETS = ("openbb_fmp_cache_test", "openbb_fmp_cache")

# ---- column type aliases (data-model.md 1.1) -------------------------------
ID = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin"
ROWID = "BIGINT UNSIGNED"
RID = "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
HASH = "CHAR(64) CHARACTER SET ascii"
MONEY = "DECIMAL(24,8)"
UNITS = "DECIMAL(30,12)"
PRICE = "DECIMAL(24,10)"
RATE = "DECIMAL(24,12)"
CCY = "CHAR(3) CHARACTER SET ascii NOT NULL"
TS = "DATETIME(6)"
VSTATE = "ENUM('value','null','absent','unsupported') NOT NULL"
ENGINE = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
SENTINEL_DATE = "1000-01-01"

OBSERVED_COLS = (
    "observed_revision INT UNSIGNED NOT NULL",
    f"content_sha256 {HASH} NOT NULL",
)
PAYLOAD_COL = f"payload_id {ROWID} NOT NULL"
SEEN_COLS = (
    f"first_observed_at {TS} NOT NULL",
    f"last_observed_at {TS} NOT NULL",
)


@dataclass(frozen=True)
class Statement:
    """One DDL statement. ``kind`` is ``table`` or ``trigger``."""

    kind: str
    name: str
    table: str
    sql: str


@dataclass(frozen=True)
class _Table:
    name: str
    columns: tuple[Any, ...]  # str or (name, type) for a value+state pair
    keys: tuple[str, ...] = ()
    # Columns an UPDATE may touch (guarded tables only).
    mutable: frozenset[str] | None = None
    guard: str = "none"  # none | observed | payload | child | batch


def _val(col: str, typ: str) -> tuple[str, str]:
    return (col, typ)


def _expand(table: str, columns: tuple[Any, ...]) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    checks: list[str] = []
    for col in columns:
        if isinstance(col, tuple):
            name, typ = col
            lines.append(f"{name} {typ} NULL")
            lines.append(f"{name}_state {VSTATE}")
            checks.append(
                f"CONSTRAINT chk_{table}_{name} "
                f"CHECK (({name}_state = 'value') = ({name} IS NOT NULL))"
            )
        else:
            lines.append(col)
    return lines, checks


def _column_names(table: _Table) -> list[str]:
    names = []
    for col in table.columns:
        if isinstance(col, tuple):
            names += [col[0], f"{col[0]}_state"]
        else:
            names.append(col.split()[0])
    names.append("created_at")
    return names


def _render_table(table: _Table) -> str:
    lines, checks = _expand(table.name, table.columns)
    lines.append(f"created_at {TS} NOT NULL DEFAULT CURRENT_TIMESTAMP(6)")
    body = ",\n    ".join(lines + list(table.keys) + checks)
    return f"CREATE TABLE IF NOT EXISTS {table.name} (\n    {body}\n) {ENGINE}"


def _uq(name: str, *cols: str) -> str:
    return f"UNIQUE KEY {name} ({', '.join(cols)})"


def _fk(table: str, col: str, ref: str, ref_col: str = "id") -> str:
    return (
        f"CONSTRAINT fk_{table}_{col} FOREIGN KEY ({col}) "
        f"REFERENCES {ref} ({ref_col})"
    )


PK_ROWID = f"id {ROWID} NOT NULL AUTO_INCREMENT PRIMARY KEY"
_SEEN_MUTABLE = frozenset({"last_observed_at"})

TABLES: tuple[_Table, ...] = (
    _Table(
        "source_sync_runs",
        (
            f"id {ID} NOT NULL PRIMARY KEY",
            f"binding_id {ID} NOT NULL",
            f"consent_policy_id {ID} NOT NULL",
            "policy_epoch BIGINT UNSIGNED NOT NULL",
            "requested_by ENUM('owner','schedule') NOT NULL",
            "scope JSON NOT NULL",
            "state ENUM('queued','fetching','incomplete','validating','complete',"
            "'failed','cancelled','paused') NOT NULL",
            "attempts SMALLINT UNSIGNED NOT NULL",
            "counters JSON NOT NULL",
            "error_class VARCHAR(40) NULL",
            f"queued_at {TS} NOT NULL",
            f"started_at {TS} NULL",
            f"heartbeat_at {TS} NULL",
            f"finished_at {TS} NULL",
        ),
        ("INDEX idx_sync_runs_binding_state (binding_id, state)",),
    ),
    _Table(
        "source_payloads",
        (
            PK_ROWID,
            f"content_hmac {HASH} NOT NULL",
            "key_id VARCHAR(32) CHARACTER SET ascii NOT NULL",
            "ciphertext LONGBLOB NOT NULL",
            "media_type VARCHAR(64) NOT NULL",
            "schema_version VARCHAR(40) NOT NULL",
            "operation VARCHAR(64) CHARACTER SET ascii NOT NULL",
            "request_params JSON NOT NULL",
            "byte_length INT UNSIGNED NOT NULL",
            f"erased_at {TS} NULL",
        ),
        (_uq("uq_payloads_content_hmac", "content_hmac"),),
        frozenset({"ciphertext", "erased_at"}),
        "payload",
    ),
    _Table(
        "source_snapshot_batches",
        (
            f"id {ID} NOT NULL PRIMARY KEY",
            f"binding_id {ID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            "resource ENUM('accounts','connections','balances_v2','positions_all',"
            "'tax_lots','orders','capabilities') NOT NULL",
            f"sync_run_id {ID} NOT NULL",
            f"source_as_of {TS} NULL",
            f"retrieved_at {TS} NOT NULL",
            "completion_state ENUM('open','incomplete','complete','complete_empty',"
            "'quarantined') NOT NULL",
            "page_count INT UNSIGNED NOT NULL",
            "row_count INT UNSIGNED NOT NULL",
            "schema_version VARCHAR(40) NOT NULL",
            "adapter_version VARCHAR(32) NOT NULL",
            f"payload_set_hmac {HASH} NULL",
            f"content_sha256 {HASH} NULL",
            f"committed_at {TS} NULL",
        ),
        (
            "INDEX idx_batches_account_resource "
            "(binding_id, remote_account_id, resource, retrieved_at)",
            _fk("source_snapshot_batches", "sync_run_id", "source_sync_runs"),
            "CHECK (completion_state <> 'complete_empty' OR row_count = 0)",
            "CHECK (completion_state <> 'complete' OR row_count > 0)",
        ),
        guard="batch",
    ),
    _Table(
        "source_payload_observations",
        (
            PK_ROWID,
            f"payload_id {ROWID} NOT NULL",
            f"sync_run_id {ID} NOT NULL",
            f"batch_id {ID} NULL",
            "page_locator VARCHAR(64) CHARACTER SET ascii NOT NULL",
            f"observed_at {TS} NOT NULL",
        ),
        (
            _uq("uq_payload_obs", "sync_run_id", "payload_id", "page_locator"),
            _fk("source_payload_observations", "payload_id", "source_payloads"),
            _fk("source_payload_observations", "batch_id", "source_snapshot_batches"),
            _fk("source_payload_observations", "sync_run_id", "source_sync_runs"),
        ),
        frozenset(),
        "observed",
    ),
    _Table(
        "source_fetch_coverage",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            "resource VARCHAR(32) NOT NULL",
            f"window_start DATE NOT NULL DEFAULT '{SENTINEL_DATE}'",
            f"window_end DATE NOT NULL DEFAULT '{SENTINEL_DATE}'",
            "returned_start DATE NULL",
            "returned_end DATE NULL",
            f"batch_id {ID} NULL",
            "state ENUM('not_fetched','incomplete','complete','verified_empty',"
            "'unsupported','unverified','error') NOT NULL",
            "complete_through DATE NULL",
            "page_count INT UNSIGNED NOT NULL",
            "initial_sync_state ENUM('pending','in_progress','done','unknown') "
            "NOT NULL",
            f"sync_run_id {ID} NOT NULL",
            "error_class VARCHAR(40) NULL",
            f"recorded_at {TS} NOT NULL",
        ),
        (
            _uq(
                "uq_coverage_scope",
                "binding_id",
                "remote_account_id",
                "resource",
                "sync_run_id",
                "window_start",
                "window_end",
            ),
            _fk("source_fetch_coverage", "batch_id", "source_snapshot_batches"),
            _fk("source_fetch_coverage", "sync_run_id", "source_sync_runs"),
        ),
    ),
    _Table(
        "source_connections",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            "provider VARCHAR(32) CHARACTER SET ascii NOT NULL",
            f"remote_connection_id {RID} NOT NULL",
            *OBSERVED_COLS,
            "brokerage_slug VARCHAR(64) NOT NULL",
            "connection_type VARCHAR(16) NULL",
            "disabled TINYINT(1) NULL",
            "disabled_reason_class VARCHAR(40) NULL",
            PAYLOAD_COL,
            *SEEN_COLS,
        ),
        (
            _uq(
                "uq_connections_rev",
                "binding_id",
                "remote_connection_id",
                "observed_revision",
            ),
            _uq(
                "uq_connections_hash",
                "binding_id",
                "remote_connection_id",
                "content_sha256",
            ),
            _fk("source_connections", "payload_id", "source_payloads"),
        ),
        _SEEN_MUTABLE,
        "observed",
    ),
    _Table(
        "source_accounts",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            f"remote_connection_id {RID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            *OBSERVED_COLS,
            "account_kind VARCHAR(32) NOT NULL",
            "reported_type VARCHAR(64) NULL",
            "cash_or_margin ENUM('cash','margin','unknown') NULL",
            f"reported_currency {CCY}",
            "masked_label VARCHAR(100) NOT NULL",
            f"removed_at {TS} NULL",
            PAYLOAD_COL,
            *SEEN_COLS,
        ),
        (
            _uq(
                "uq_accounts_rev",
                "binding_id",
                "remote_account_id",
                "observed_revision",
            ),
            _uq(
                "uq_accounts_hash",
                "binding_id",
                "remote_account_id",
                "content_sha256",
            ),
            _fk("source_accounts", "payload_id", "source_payloads"),
        ),
        frozenset({"last_observed_at", "removed_at"}),
        "observed",
    ),
    _Table(
        "source_account_aliases",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            "alias_kind ENUM('reconnect_successor','joint_duplicate',"
            "'cross_connection') NOT NULL",
            f"related_binding_id {ID} NOT NULL DEFAULT ''",
            f"related_remote_account_id {RID} NOT NULL DEFAULT ''",
            "evidence JSON NOT NULL",
            f"observed_at {TS} NOT NULL",
        ),
        (
            _uq(
                "uq_aliases_pair",
                "binding_id",
                "remote_account_id",
                "alias_kind",
                "related_binding_id",
                "related_remote_account_id",
            ),
        ),
        frozenset(),
        "observed",
    ),
    _Table(
        "source_instruments",
        (
            PK_ROWID,
            "provider VARCHAR(32) CHARACTER SET ascii NOT NULL",
            f"remote_instrument_id {RID} NOT NULL",
            *OBSERVED_COLS,
            "kind VARCHAR(32) NOT NULL",
            "symbol VARCHAR(64) NULL",
            "raw_symbol VARCHAR(64) NULL",
            "exchange_mic VARCHAR(16) NULL",
            f"currency {CCY}",
            "cusip CHAR(9) CHARACTER SET ascii NULL",
            "isin CHAR(12) CHARACTER SET ascii NULL",
            "figi CHAR(12) CHARACTER SET ascii NULL",
            "description VARCHAR(255) NULL",
            "derivative_attrs JSON NULL",
            PAYLOAD_COL,
            *SEEN_COLS,
        ),
        (
            _uq(
                "uq_instruments_rev",
                "provider",
                "remote_instrument_id",
                "observed_revision",
            ),
            _uq(
                "uq_instruments_hash",
                "provider",
                "remote_instrument_id",
                "content_sha256",
            ),
            _fk("source_instruments", "payload_id", "source_payloads"),
        ),
        _SEEN_MUTABLE,
        "observed",
    ),
    _Table(
        "source_balance_snapshots",
        (
            PK_ROWID,
            f"batch_id {ID} NOT NULL",
            "component VARCHAR(48) NOT NULL",
            f"currency {CCY}",
            _val("amount", MONEY),
        ),
        (
            _uq("uq_balance_component", "batch_id", "component", "currency"),
            _fk("source_balance_snapshots", "batch_id", "source_snapshot_batches"),
        ),
        frozenset(),
        "child",
    ),
    _Table(
        "source_position_snapshots",
        (
            PK_ROWID,
            f"batch_id {ID} NOT NULL",
            f"remote_instrument_id {RID} NOT NULL",
            "position_discriminator VARCHAR(64) NOT NULL DEFAULT ''",
            _val("units", UNITS),
            _val("price", PRICE),
            _val("cost_basis_reported", PRICE),
            "cost_basis_semantics ENUM('per_unit','total','unknown') NOT NULL",
            f"currency {CCY}",
            "cash_equivalent TINYINT(1) NULL",
            "absent_fields JSON NOT NULL",
        ),
        (
            _uq(
                "uq_position_identity",
                "batch_id",
                "remote_instrument_id",
                "position_discriminator",
            ),
            _fk("source_position_snapshots", "batch_id", "source_snapshot_batches"),
        ),
        frozenset(),
        "child",
    ),
    _Table(
        "source_tax_lot_snapshots",
        (
            PK_ROWID,
            f"batch_id {ID} NOT NULL",
            f"remote_instrument_id {RID} NOT NULL",
            "position_discriminator VARCHAR(64) NOT NULL DEFAULT ''",
            "lot_key VARCHAR(140) NOT NULL",
            f"remote_lot_id {RID} NULL",
            f"original_purchase_at {TS} NULL",
            _val("quantity", UNITS),
            _val("purchased_price", PRICE),
            _val("cost_basis", MONEY),
            _val("current_value", MONEY),
            "position_type VARCHAR(16) NULL",
        ),
        (
            _uq(
                "uq_tax_lot_identity",
                "batch_id",
                "remote_instrument_id",
                "position_discriminator",
                "lot_key",
            ),
            _fk("source_tax_lot_snapshots", "batch_id", "source_snapshot_batches"),
        ),
        frozenset(),
        "child",
    ),
    _Table(
        "source_transactions",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            "identity_key VARCHAR(160) NOT NULL",
            f"remote_transaction_id {RID} NULL",
            *OBSERVED_COLS,
            "original_type VARCHAR(64) NOT NULL",
            "trade_date DATE NOT NULL",
            f"trade_at {TS} NULL",
            "time_precision ENUM('date','datetime') NOT NULL",
            "settlement_date DATE NULL",
            f"remote_instrument_id {RID} NULL",
            _val("units", UNITS),
            _val("price", PRICE),
            _val("amount", MONEY),
            _val("fee", MONEY),
            _val("fx_rate", RATE),
            f"currency {CCY}",
            "description TEXT NULL",
            f"sync_run_id {ID} NOT NULL",
            f"coverage_id {ROWID} NOT NULL",
            PAYLOAD_COL,
            *SEEN_COLS,
        ),
        (
            _uq(
                "uq_txn_rev",
                "binding_id",
                "remote_account_id",
                "identity_key",
                "observed_revision",
            ),
            _uq(
                "uq_txn_hash",
                "binding_id",
                "remote_account_id",
                "identity_key",
                "content_sha256",
            ),
            _fk("source_transactions", "sync_run_id", "source_sync_runs"),
            _fk("source_transactions", "coverage_id", "source_fetch_coverage"),
            _fk("source_transactions", "payload_id", "source_payloads"),
        ),
        _SEEN_MUTABLE,
        "observed",
    ),
    _Table(
        "source_order_observations",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            f"remote_order_id {RID} NOT NULL",
            *OBSERVED_COLS,
            "status VARCHAR(32) NULL",
            "action VARCHAR(32) NULL",
            "order_type VARCHAR(32) NULL",
            "time_in_force VARCHAR(32) NULL",
            f"remote_instrument_id {RID} NULL",
            _val("total_quantity", UNITS),
            _val("filled_quantity", UNITS),
            _val("canceled_quantity", UNITS),
            _val("open_quantity", UNITS),
            _val("execution_price", PRICE),
            _val("limit_price", PRICE),
            _val("stop_price", PRICE),
            f"placed_at {TS} NULL",
            f"updated_at_remote {TS} NULL",
            f"executed_at {TS} NULL",
            PAYLOAD_COL,
            *SEEN_COLS,
        ),
        (
            _uq(
                "uq_orders_rev",
                "binding_id",
                "remote_account_id",
                "remote_order_id",
                "observed_revision",
            ),
            _uq(
                "uq_orders_hash",
                "binding_id",
                "remote_account_id",
                "remote_order_id",
                "content_sha256",
            ),
            _fk("source_order_observations", "payload_id", "source_payloads"),
        ),
        _SEEN_MUTABLE,
        "observed",
    ),
    _Table(
        "source_capabilities",
        (
            PK_ROWID,
            f"binding_id {ID} NOT NULL",
            f"remote_account_id {RID} NOT NULL",
            "resource VARCHAR(32) NOT NULL",
            *OBSERVED_COLS,
            "support_state ENUM('verified_supported','unsupported','unverified') "
            "NOT NULL",
            "supported_fields JSON NOT NULL",
            "history_limit_days INT NULL",
            "latency_note VARCHAR(255) NULL",
            "evidence_kind ENUM('probe','sync','owner_attested','billing_blocked') "
            "NOT NULL",
            f"evidence_at {TS} NOT NULL",
        ),
        (
            _uq(
                "uq_capabilities_rev",
                "binding_id",
                "remote_account_id",
                "resource",
                "observed_revision",
            ),
        ),
        frozenset(),
        "observed",
    ),
)

VERSION_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations (\n"
    "    version VARCHAR(64) CHARACTER SET ascii NOT NULL PRIMARY KEY,\n"
    f"    applied_at {TS} NOT NULL DEFAULT CURRENT_TIMESTAMP(6)\n"
    f") {ENGINE}"
)

_BATCHES = "source_snapshot_batches"


def _signal(message: str) -> str:
    return f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{message}';"


_EVENT_SUFFIX = {"INSERT": "i", "UPDATE": "u", "DELETE": "d"}


def _trigger(table: str, event: str, body: str) -> Statement:
    """``BEFORE <event>`` trigger named ``trg_<table>_b<i|u|d>``."""
    name = f"trg_{table}_b{_EVENT_SUFFIX[event]}"
    _migrate.check_trigger_body(name, body)
    sql = (
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} FOR EACH ROW\n"
        f"BEGIN\n{body}\nEND"
    )
    return Statement("trigger", name, table, sql)


def _immutable_compare(table: _Table, extra_mutable: frozenset[str]) -> str:
    cols = [c for c in _column_names(table) if c not in extra_mutable]
    return " AND ".join(f"OLD.{c} <=> NEW.{c}" for c in cols)


def _delete_blocker(table: str) -> Statement:
    return _trigger(
        table,
        "DELETE",
        f"    {_signal(table + ' is append-only: rows are never removed')}",
    )


def _committed_batch(ref: str) -> str:
    return (
        f"EXISTS (SELECT 1 FROM {_BATCHES} b "  # noqa: S608
        f"WHERE b.id = {ref}.batch_id AND b.committed_at IS NOT NULL)"
    )


def _guard_triggers(table: _Table) -> list[Statement]:
    name = table.name
    out: list[Statement] = []
    if table.guard == "observed":
        mutable = table.mutable or frozenset()
        out.append(
            _trigger(
                name,
                "UPDATE",
                f"    IF NOT ({_immutable_compare(table, mutable)}) THEN\n"
                f"        {_signal(name + ' is append-only: evidence columns are immutable')}\n"
                "    END IF;",
            )
        )
        out.append(_delete_blocker(name))
        if name == "source_payload_observations":
            out.append(
                _trigger(
                    name,
                    "INSERT",
                    f"    IF {_committed_batch('NEW')} THEN\n"
                    f"        {_signal(name + ': rows of a committed batch are frozen')}\n"
                    "    END IF;",
                )
            )
    elif table.guard == "payload":
        cond = _immutable_compare(table, frozenset({"ciphertext", "erased_at"}))
        out.append(
            _trigger(
                name,
                "UPDATE",
                f"    IF NOT ({cond})\n"
                "       OR (NOT (OLD.ciphertext <=> NEW.ciphertext) "
                "AND NEW.erased_at IS NULL)\n"
                "       OR (NEW.erased_at IS NOT NULL "
                "AND LENGTH(NEW.ciphertext) <> 0)\n"
                "       OR OLD.erased_at IS NOT NULL THEN\n"
                f"        {_signal(name + ' payload may only change by erasure')}\n"
                "    END IF;",
            )
        )
        out.append(_delete_blocker(name))
    elif table.guard == "child":
        for event, ref in (
            ("INSERT", "NEW"),
            ("UPDATE", "OLD"),
            ("DELETE", "OLD"),
        ):
            msg = f"{name}: rows of a committed batch are frozen"
            cond = _committed_batch(ref)
            if event == "UPDATE":
                cond = f"{cond} OR {_committed_batch('NEW')}"
            out.append(
                _trigger(
                    name,
                    event,
                    f"    IF {cond} THEN\n        {_signal(msg)}\n    END IF;",
                )
            )
    elif table.guard == "batch":
        out.append(
            _trigger(
                name,
                "INSERT",
                "    IF NEW.committed_at IS NOT NULL THEN\n"
                f"        {_signal('a batch cannot be inserted already committed')}\n"
                "    END IF;",
            )
        )
        out.append(
            _trigger(
                name,
                "UPDATE",
                "    IF OLD.committed_at IS NOT NULL THEN\n"
                f"        {_signal('committed batch is frozen')}\n"
                "    END IF;\n"
                "    IF NEW.committed_at IS NOT NULL AND (\n"
                "        NEW.completion_state = 'open'\n"
                "        OR NEW.content_sha256 IS NULL\n"
                "        OR (NEW.completion_state = 'complete_empty' "
                "AND NEW.row_count <> 0)\n"
                "        OR (NEW.completion_state = 'complete' "
                "AND NEW.row_count = 0)) THEN\n"
                f"        {_signal('invalid batch commit')}\n"
                "    END IF;",
            )
        )
        out.append(
            _trigger(
                name,
                "DELETE",
                "    IF OLD.committed_at IS NOT NULL THEN\n"
                f"        {_signal('committed batch is frozen')}\n"
                "    END IF;",
            )
        )
    else:  # free-moving state tables: nothing is ever removed
        out.append(_delete_blocker(name))
    return out


def statements() -> list[Statement]:
    """Every DDL statement in apply order: version table, tables, then triggers."""
    out = [
        Statement("table", "schema_migrations", "schema_migrations", VERSION_TABLE_DDL)
    ]
    for table in TABLES:
        out.append(Statement("table", table.name, table.name, _render_table(table)))
    for table in TABLES:
        out.extend(_guard_triggers(table))
    return out


# ---- grants (text only) -----------------------------------------------------

_TYPED = (
    "source_balance_snapshots",
    "source_position_snapshots",
    "source_tax_lot_snapshots",
    "source_transactions",
    "source_snapshot_batches",
    "source_fetch_coverage",
    "source_capabilities",
    "source_connections",
    "source_accounts",
    "source_instruments",
    "source_account_aliases",
    "source_order_observations",
)


# Columns the guard triggers read on the INSERT / batch-commit path. A trigger
# runs with its definer's privileges, and the definer is the account that
# applied the DDL (pdp_migrator), so the migrator needs SELECT on exactly these.
# Identifiers, batch state and the rebuild hash only: no amount, price, quantity
# or payload column is listed.
MIGRATOR_TRIGGER_COLUMNS: dict[str, tuple[str, ...]] = {
    "source_snapshot_batches": (
        "id",
        "committed_at",
        "completion_state",
        "content_sha256",
        "row_count",
    ),
    "source_balance_snapshots": ("batch_id",),
    "source_position_snapshots": ("batch_id",),
    "source_tax_lot_snapshots": ("batch_id",),
    "source_payload_observations": (
        "id",
        "payload_id",
        "batch_id",
        "sync_run_id",
        "page_locator",
        "observed_at",
        "created_at",
    ),
}

_ROLES = (
    "pdp_sync_writer",
    "pdp_publisher",
    "pdp_owner_control",
    "pdp_mirror_reader",
    "pdp_payload_reader",
    "pdp_migrator",
)


def _role_grants() -> list[str]:
    """Phase 1 (owner, BEFORE ``--apply``): roles, migrator DDL, version table."""
    s = TARGET_DATABASE
    quoted = ", ".join(f"'{r}'" for r in _ROLES)
    version_ddl = VERSION_TABLE_DDL.replace(
        "EXISTS schema_migrations", f"EXISTS {s}.schema_migrations"
    )
    return [
        f"CREATE ROLE IF NOT EXISTS {quoted};",
        "GRANT CREATE, ALTER, INDEX, CREATE VIEW, TRIGGER, REFERENCES "
        f"ON {s}.* TO 'pdp_migrator';",
        # schema_migrations must exist before it can be granted on.
        f"{version_ddl};",
        f"GRANT SELECT, INSERT ON {s}.schema_migrations TO 'pdp_migrator';",
    ]


def _migrator_trigger_grants() -> list[str]:
    s = TARGET_DATABASE
    return [
        f"GRANT SELECT ({', '.join(cols)}) ON {s}.{table} TO 'pdp_migrator';"
        for table, cols in MIGRATOR_TRIGGER_COLUMNS.items()
    ]


def grant_statements(phase: str = "all") -> list[str]:
    """GRANT text for the mirror roles (privileges.md). Never executed here.

    ``roles`` is phase 1 (before ``--apply``), ``tables`` phase 2 (after it:
    per-table grants need the tables), ``all`` both in that order.
    """
    if phase == "roles":
        return _role_grants()
    if phase == "tables":
        return _table_grants()
    return _role_grants() + _table_grants()


def _table_grants() -> list[str]:
    """Phase 2 (owner, AFTER ``--apply``): per-table role and trigger grants."""
    s = TARGET_DATABASE
    out: list[str] = []
    out += [
        # per-table: schema_migrations is migrator-only (no schema-wide grant)
        *(
            f"GRANT SELECT, INSERT ON {s}.{t.name} TO 'pdp_sync_writer';"
            for t in TABLES
        ),
        "GRANT UPDATE (state, attempts, counters, error_class, started_at, "
        f"heartbeat_at, finished_at) ON {s}.source_sync_runs TO 'pdp_sync_writer';",
        "GRANT UPDATE (completion_state, page_count, row_count, payload_set_hmac, "
        f"content_sha256, committed_at) ON {s}.source_snapshot_batches "
        "TO 'pdp_sync_writer';",
        "GRANT UPDATE (state, complete_through, page_count, initial_sync_state, "
        "returned_start, returned_end, error_class, recorded_at) "
        f"ON {s}.source_fetch_coverage TO 'pdp_sync_writer';",
    ]
    for table in (
        "source_connections",
        "source_accounts",
        "source_instruments",
        "source_transactions",
        "source_order_observations",
    ):
        out.append(
            f"GRANT UPDATE (last_observed_at) ON {s}.{table} TO 'pdp_sync_writer';"
        )
    out.append(
        f"GRANT UPDATE (removed_at) ON {s}.source_accounts TO 'pdp_sync_writer';"
    )
    for table in _TYPED:
        out.append(f"GRANT SELECT ON {s}.{table} TO 'pdp_publisher';")
    out += [
        f"GRANT INSERT ON {s}.source_sync_runs TO 'pdp_owner_control';",
        "GRANT SELECT (id, binding_id, requested_by, state, attempts, error_class, "
        "queued_at, started_at, heartbeat_at, finished_at) "
        f"ON {s}.source_sync_runs TO 'pdp_owner_control';",
    ]
    for table in (*_TYPED, "source_sync_runs"):
        out.append(f"GRANT SELECT ON {s}.{table} TO 'pdp_mirror_reader';")
    out += [
        f"GRANT SELECT ON {s}.source_payloads TO 'pdp_payload_reader';",
        f"GRANT SELECT ON {s}.source_payload_observations TO 'pdp_payload_reader';",
    ]
    out += _migrator_trigger_grants()
    return out


# ---- CLI ---------------------------------------------------------------------


def resolve_target(database: str | None) -> str:
    """Return the only permitted target, or raise ``ValueError`` (refusal)."""
    name = TARGET_DATABASE if database is None else database
    lowered = name.strip().lower()
    if lowered in FORBIDDEN_TARGETS:
        raise ValueError(
            f"refusing target {lowered!r}: the FMP cache schemas are never "
            f"a DDL target (only {TARGET_DATABASE!r} is allowed)"
        )
    if name != TARGET_DATABASE:
        raise ValueError(
            f"refusing target: only {TARGET_DATABASE!r} is allowed for this migration"
        )
    return name


def render_ddl() -> str:
    """Return the DDL text a dry run prints (triggers in DELIMITER blocks)."""
    parts: list[str] = []
    for st in statements():
        if st.kind == "trigger":
            parts.append(f"DELIMITER //\n{st.sql}//\nDELIMITER ;")
        else:
            parts.append(st.sql + ";")
    return "\n\n".join(parts)


_SETTING_NAMES = ("HOST", "PORT", "USER", "PASSWORD", "NAME")


def _env(name: str) -> str:
    return os.environ.get(f"PDP_MIRROR_DB_{name}", "")


def _tls() -> dict[str, Any]:
    """``PDP_MIRROR_DB_TLS``: required (default), verify or disabled (#1610)."""
    return tls_kwargs_from_env("PDP_MIRROR_DB_", _env("HOST"))


def _check_settings(target: str) -> None:
    missing = [f"PDP_MIRROR_DB_{n}" for n in _SETTING_NAMES if not _env(n)]
    if missing:
        raise ValueError(
            "missing required settings (no fallback to DB_*/MYSQL_*): "
            + ", ".join(missing)
        )
    if _env("NAME") != target:
        raise ValueError(
            f"refusing: PDP_MIRROR_DB_NAME must equal {target!r}, got a different "
            "database name"
        )
    _tls()  # DbTlsError is a ValueError: refuse a bad TLS setting up front


def _connect(database: str) -> Any:
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return pymysql.connect(
        host=_env("HOST"),
        port=int(_env("PORT")),
        user=_env("USER"),
        password=_env("PASSWORD"),
        database=database,
        charset="utf8mb4",
        connect_timeout=10,
        **_tls(),
    )


def check_settings(target: str) -> None:
    """Public mirror target check (``PDP_MIRROR_DB_*`` only); raises ValueError."""
    _check_settings(target)


def connect(database: str) -> Any:
    """Open a transactional (autocommit off) connection to the mirror schema."""
    conn = _connect(resolve_target(database))
    conn.autocommit(False)
    return conn


def declared_triggers() -> dict[str, frozenset[str]]:
    """``{table: trigger names}`` both mirror migrations declare (#1727)."""
    from . import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        migrate_mirror_erasure as erasure,
    )

    stmts = [s for s in statements() if s.kind == "trigger"]
    stmts += erasure.erasure_table_triggers() + erasure.insert_guards()
    stmts += erasure.delete_triggers()
    out: dict[str, set[str]] = {}
    for st in stmts:
        out.setdefault(st.table, set()).add(st.name)
    return {k: frozenset(v) for k, v in out.items()}


def verify_existing_trigger(
    cur: Any,
    st: Statement,
    identity: tuple[str, str],
    replacements: tuple[Statement, ...] = (),
) -> None:
    """Refuse (``TriggerMismatch``) unless the stored trigger matches ``st`` (#1727).

    A matching entry of ``replacements`` (same name, declared by a later
    migration) is accepted too.
    """
    _migrate.verify_trigger(
        cur,
        st.name,
        _migrate.definition_from_ddl(st.sql),
        *identity,
        alternatives=[
            _migrate.definition_from_ddl(r.sql)
            for r in replacements
            if r.name == st.name
        ],
    )


def _later_replacements() -> tuple[Statement, ...]:
    """``BEFORE DELETE`` triggers ``mirror_erasure_001`` replaces under our names."""
    from . import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        migrate_mirror_erasure as erasure,
    )

    return tuple(erasure.delete_triggers())


def _apply(conn: Any, target: str) -> int:
    try:
        return _apply_checked(conn, target)
    except _migrate.TriggerMismatch as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2


def _apply_checked(conn: Any, target: str) -> int:
    cur = conn.cursor()
    cur.execute("SELECT DATABASE()")
    row = cur.fetchone()
    if not row or row[0] != target:
        print(
            f"refusing: connection resolved to {row[0] if row else None!r}, "
            f"expected {target!r}; nothing executed",
            file=sys.stderr,
        )
        return 2
    cur.execute(VERSION_TABLE_DDL)
    cur.execute(
        "SELECT 1 FROM schema_migrations WHERE version = %s", (MIGRATION_VERSION,)
    )
    if cur.fetchone() is not None:
        print(f"{MIGRATION_VERSION} is up to date: nothing to do")
        return 0
    _migrate.refuse_unexpected_triggers(cur, declared_triggers())
    identity: tuple[str, str] | None = None
    created = 0
    for st in statements():
        if st.kind == "table":
            cur.execute(st.sql)
            continue
        cur.execute(
            "SELECT 1 FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s",
            (st.name,),
        )
        if cur.fetchone() is not None:
            identity = identity or _migrate.session_identity(cur)
            verify_existing_trigger(cur, st, identity, _later_replacements())
            continue
        cur.execute(st.sql)
        created += 1
    cur.execute(
        "INSERT INTO schema_migrations (version) VALUES (%s)", (MIGRATION_VERSION,)
    )
    conn.commit()
    print(
        f"applied {MIGRATION_VERSION}: {len(TABLES)} mirror tables, "
        f"{created} triggers created"
    )
    return 0


def run(
    argv: list[str] | None = None,
    connect: Callable[[str], Any] | None = None,
) -> int:
    """CLI entry point; ``connect(database)`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create the SnapTrade source-mirror schema objects "
        "(dry run by default)."
    )
    parser.add_argument(
        "--database",
        default=None,
        help=f"target database; only {TARGET_DATABASE} is accepted",
    )
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    parser.add_argument(
        "--emit-grants",
        nargs="?",
        const="all",
        default=None,
        choices=("all", "roles", "tables"),
        help="print the GRANT text for the mirror roles (never executed): roles "
        "(phase 1, before --apply), tables (phase 2, after --apply) or both",
    )
    args = parser.parse_args(argv)

    try:
        target = resolve_target(args.database)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.emit_grants == "all":
        print("-- phase 1/2: roles and migrator grants (run BEFORE --apply)")
        print("\n".join(grant_statements("roles")))
        print("-- phase 2/2: per-table grants (run AFTER --apply)")
        print("\n".join(grant_statements("tables")))
        return 0
    if args.emit_grants:
        print("\n".join(grant_statements(args.emit_grants)))
        return 0

    print(f"target database: {target}")
    print(render_ddl())
    if not args.apply:
        print("dry run: nothing executed (add --apply to create the objects)")
        return 0

    try:
        _check_settings(target)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not args.yes:
        typed = input(f"type the database name to apply to {target}: ")
        if typed.strip() != target:
            print("aborted: database name did not match")
            return 2
    conn = None
    try:
        conn = (connect or _connect)(target)
        return _apply(conn, target)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(run())
