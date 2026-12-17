"""Additive migration: canonical fact tables of ``openbb_portfolio`` (FS-012a, #1552).

Creates data-model 3.5-3.8 (account snapshots, balances, position snapshots,
activities with revisions and source links, transfer links, order and execution
observations, open and realized lots, lot source links). DRY RUN by default; it
only ever ``CREATE TABLE IF NOT EXISTS``.

Ordering: this migration runs AFTER ``portfolio_core`` (FS-011) because its foreign
keys reference ``owners``, ``accounts`` and ``instruments``. ``Migration.requires``
makes ``--apply`` abort with exit code 2, before any DDL, when core's version row
is missing from ``schema_migrations``. The publication, lineage and decision tables
(``ingest_receipts``, ``canonical_generations``, ``source_lineage``, ...) and the
legacy importer are FS-012b; ``generation_id`` and ``decision_id`` columns here are
therefore plain ``CHAR(36)`` with no FK, and FS-012b may add the constraints.
``activities.effective_revision_id`` has no FK either (circular with revisions).
Valuation tables (data-model 3.9) are not part of this issue.

Owner commands (PDP_PORTFOLIO_DB_HOST/PORT/USER/PASSWORD set for the migrator
account; ``DB_*`` is never read)::

    python -m portfolio_utils.portfolio_db.migrate_core    --apply      # first
    python -m portfolio_utils.portfolio_db.migrate_facts                 # dry run
    python -m portfolio_utils.portfolio_db.migrate_facts --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_facts --apply
    python -m portfolio_utils.portfolio_db.migrate_facts --emit-grants=tables

Design rules: exact DECIMAL scales (money 24,8; units 30,12; price 24,10; fx 24,12);
every nullable decimal has a paired ``<col>_state`` (data-model 1.1 VSTATE) and a
CHECK ``(state = 'value') = (col IS NOT NULL)``, so a zero has exactly one form
(``value`` with 0); evidence tables carry ``valid_as_of`` and ``observed_at`` for
as-known-at reads; the snapshot header exists on its own (``complete`` needs rows,
``complete_empty`` has none, and a trigger refuses children under a
``complete_empty`` header); every FK is owner-scoped ``(owner_id, <parent>_id)``;
committed evidence refuses UPDATE by trigger; no unique key holds a float or a
quantity.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import (
    CCY,
    ID,
    MIGRATION_NAME as CORE_NAME,
    MIGRATION_VERSION as CORE_VERSION,
    SKEY,
    SOURCE_KINDS,
    TAIL,
    TS,
    fk as _fk,
    owner_id_key,
)

MIGRATION_NAME = "portfolio_facts"
MIGRATION_VERSION = "1"

ROWID = "BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY"
UUID_PK = f"{ID} NOT NULL PRIMARY KEY"
HASH = "CHAR(64) CHARACTER SET ascii"
MONEY = "DECIMAL(24,8)"
UNITS = "DECIMAL(30,12)"
PRICE = "DECIMAL(24,10)"
RATE = "DECIMAL(24,12)"
STATE = "ENUM('value','null','absent','unsupported')"  # data-model 1.1 VSTATE
TERM = "ENUM('ST','LT','')"
CREATED = "created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)"


def _decs(*specs: tuple[str, str]) -> list[str]:
    """Nullable decimal columns, each followed by its paired state column."""
    cols: list[str] = []
    for col, typ in specs:
        cols += [
            f"{col} {typ} NULL",
            f"{col}_state {STATE} NOT NULL DEFAULT 'absent'",
        ]
    return cols


def _table(
    name: str,
    pk: str,
    columns: list[str],
    keys: list[str],
    states: tuple[str, ...] = (),
) -> Table:
    """Render one table: ``owner_id`` + owner FK are added for every fact table."""
    checks = [
        f"CONSTRAINT ck_{name}_{c}_state CHECK "
        f"(({c}_state = 'value') = ({c} IS NOT NULL))"
        for c in states
    ]
    if pk == UUID_PK:
        keys = [owner_id_key(name), *keys]
    owner = f"CONSTRAINT fk_{name}_owner FOREIGN KEY (owner_id) REFERENCES owners (id)"
    body = ",\n    ".join(
        [
            f"id {pk}",
            f"owner_id {ID} NOT NULL",
            *columns,
            CREATED,
            *keys,
            *checks,
            owner,
        ]
    )
    return Table(name, f"CREATE TABLE IF NOT EXISTS {name} (\n    {body}\n) {TAIL}")


def _build_tables() -> tuple[Table, ...]:
    t: list[Table] = []

    # 3.5 snapshots -------------------------------------------------------------
    t.append(
        _table(
            "account_snapshots",
            UUID_PK,
            [
                f"account_id {ID} NOT NULL",
                "resource ENUM('positions','balances','open_lots') NOT NULL",
                f"source_kind {SOURCE_KINDS} NOT NULL",
                f"valid_as_of {TS} NOT NULL",
                f"observed_at {TS} NOT NULL",
                "completeness ENUM('complete','complete_empty','partial',"
                "'legacy_unverified') NOT NULL",
                "row_count INT NOT NULL",
                f"candidate_sha256 {HASH} NOT NULL",
                f"source_ref {SKEY} NOT NULL",
                "adapter_version VARCHAR(32) NULL",
                "normalizer_version VARCHAR(32) NULL",
            ],
            [
                "UNIQUE KEY uq_account_snapshots "
                "(account_id, resource, source_kind, candidate_sha256)",
                "INDEX idx_account_snapshots_asof "
                "(account_id, resource, valid_as_of, observed_at)",
                _fk("account_snapshots", "account_id", "accounts"),
                "CONSTRAINT ck_account_snapshots_empty CHECK "
                "(completeness <> 'complete_empty' OR row_count = 0)",
                "CONSTRAINT ck_account_snapshots_complete CHECK "
                "(completeness <> 'complete' OR row_count > 0)",
                "CONSTRAINT ck_account_snapshots_row_count CHECK (row_count >= 0)",
            ],
        )
    )
    cols = _decs(("amount", MONEY))
    t.append(
        _table(
            "balances",
            ROWID,
            [
                f"snapshot_id {ID} NOT NULL",
                "component VARCHAR(48) NOT NULL",
                f"currency {CCY} NOT NULL",
                *cols,
                "sign_convention ENUM('asset_positive','liability_positive') NOT NULL",
            ],
            [
                "UNIQUE KEY uq_balances (snapshot_id, component, currency)",
                _fk("balances", "snapshot_id", "account_snapshots"),
            ],
            states=("amount",),
        )
    )
    cols = _decs(
        ("units", UNITS),
        ("price", PRICE),
        ("market_value", MONEY),
        ("cost_basis_total", MONEY),
        ("cost_basis_per_unit", PRICE),
    )
    t.append(
        _table(
            "position_snapshots",
            ROWID,
            [
                f"snapshot_id {ID} NOT NULL",
                f"instrument_id {ID} NOT NULL",
                "position_discriminator VARCHAR(64) NOT NULL",
                "row_kind ENUM('position','legacy_lot_row') NOT NULL",
                *cols,
                f"currency {CCY} NOT NULL",
                "cash_equivalent TINYINT(1) NULL",
                "counted_in_cash ENUM('yes','no','unresolved') NOT NULL "
                "DEFAULT 'unresolved'",
                "acquired_date DATE NULL",
                "term VARCHAR(10) NULL",
                "share_source VARCHAR(50) NULL",
            ],
            [
                "UNIQUE KEY uq_position_snapshots "
                "(snapshot_id, instrument_id, position_discriminator)",
                _fk("position_snapshots", "snapshot_id", "account_snapshots"),
                _fk("position_snapshots", "instrument_id", "instruments"),
            ],
            states=(
                "units",
                "price",
                "market_value",
                "cost_basis_total",
                "cost_basis_per_unit",
            ),
        )
    )

    # 3.8 lots (snapshot-bound and realized) ------------------------------------
    cols = _decs(
        ("cost_basis_total", MONEY),
        ("cost_per_unit", PRICE),
        ("current_value", MONEY),
        ("unrealized_gain", MONEY),
    )
    t.append(
        _table(
            "open_lot_snapshots",
            ROWID,
            [
                f"snapshot_id {ID} NOT NULL",
                f"instrument_id {ID} NOT NULL",
                "lot_key VARCHAR(140) NOT NULL",
                "acquired_date DATE NULL",  # legacy has NOT NULL; never invented
                f"quantity {UNITS} NOT NULL",
                *cols,
                f"term {TERM} NOT NULL DEFAULT ''",
                f"currency {CCY} NOT NULL",
            ],
            [
                "UNIQUE KEY uq_open_lot_snapshots (snapshot_id, instrument_id, lot_key)",
                _fk("open_lot_snapshots", "snapshot_id", "account_snapshots"),
                _fk("open_lot_snapshots", "instrument_id", "instruments"),
            ],
            states=(
                "cost_basis_total",
                "cost_per_unit",
                "current_value",
                "unrealized_gain",
            ),
        )
    )
    cols = _decs(
        ("cost_basis", MONEY),
        ("gain", MONEY),
        ("wash_disallowed", MONEY),
    )
    t.append(
        _table(
            "realized_lots",
            UUID_PK,
            [
                f"account_id {ID} NOT NULL",
                f"instrument_id {ID} NOT NULL",
                f"quantity {UNITS} NOT NULL",
                "date_acquired DATE NULL",
                "date_sold DATE NOT NULL",
                f"proceeds {MONEY} NOT NULL",
                *cols,
                f"term {TERM} NOT NULL DEFAULT ''",
                f"currency {CCY} NOT NULL",
                f"valid_as_of {TS} NOT NULL",
                f"observed_at {TS} NOT NULL",
                f"generation_id {ID} NULL",  # FS-012b canonical_generations
                "status ENUM('staged','effective','superseded','rejected') "
                "NOT NULL DEFAULT 'staged'",
            ],
            [
                "INDEX idx_realized_lots_account_sold (account_id, date_sold)",
                "INDEX idx_realized_lots_asof (account_id, valid_as_of, observed_at)",
                _fk("realized_lots", "account_id", "accounts"),
                _fk("realized_lots", "instrument_id", "instruments"),
            ],
            states=("cost_basis", "gain", "wash_disallowed"),
        )
    )

    # 3.6 events ----------------------------------------------------------------
    t.append(
        _table(
            "activities",
            UUID_PK,
            [
                f"account_id {ID} NOT NULL",
                "activity_class VARCHAR(32) NOT NULL",  # 'unclassified' allowed staged
                "trade_date DATE NOT NULL",
                f"trade_at {TS} NULL",
                "time_precision ENUM('date','minute','second','subsecond') "
                "NOT NULL DEFAULT 'date'",
                "settle_date DATE NULL",
                f"instrument_id {ID} NULL",
                "status ENUM('staged','effective','superseded','rejected') "
                "NOT NULL DEFAULT 'staged'",
                f"effective_revision_id {ID} NULL",  # circular with revisions: no FK
            ],
            [
                "INDEX idx_activities_account_trade_date (account_id, trade_date)",
                _fk("activities", "account_id", "accounts"),
                _fk("activities", "instrument_id", "instruments"),
            ],
        )
    )
    cols = _decs(
        ("units", UNITS),
        ("price", PRICE),
        ("amount", MONEY),
        ("fee", MONEY),
        ("commission", MONEY),
        ("accrued_interest", MONEY),
        ("fx_rate", RATE),
    )
    t.append(
        _table(
            "activity_revisions",
            UUID_PK,
            [
                f"activity_id {ID} NOT NULL",
                "revision_no INT NOT NULL",
                f"valid_as_of {TS} NOT NULL",
                f"observed_at {TS} NOT NULL",
                "original_type VARCHAR(64) NOT NULL",
                *cols,
                f"currency {CCY} NOT NULL",
                "description VARCHAR(255) NULL",  # private
                f"content_sha256 {HASH} NOT NULL",
                f"supersedes_revision_id {ID} NULL",
                f"generation_id {ID} NULL",  # FS-012b canonical_generations
            ],
            [
                "UNIQUE KEY uq_activity_revisions (activity_id, revision_no)",
                "INDEX idx_activity_revisions_asof "
                "(activity_id, valid_as_of, observed_at)",
                _fk("activity_revisions", "activity_id", "activities"),
                _fk(
                    "activity_revisions",
                    "supersedes_revision_id",
                    "activity_revisions",
                ),
            ],
            states=(
                "units",
                "price",
                "amount",
                "fee",
                "commission",
                "accrued_interest",
                "fx_rate",
            ),
        )
    )
    t.append(
        _table(
            "activity_source_links",
            ROWID,
            [
                f"activity_id {ID} NOT NULL",
                f"revision_id {ID} NOT NULL",
                f"source_kind {SOURCE_KINDS} NOT NULL",
                f"source_key {SKEY} NOT NULL",
                "legacy_row_id BIGINT NULL",
                "link_state ENUM('primary','duplicate_evidence','candidate') "
                "NOT NULL DEFAULT 'candidate'",
                f"decision_id {ID} NULL",  # FS-012b reconciliation_decisions
            ],
            [
                "UNIQUE KEY uq_activity_source_links (source_key, revision_id)",
                "INDEX idx_activity_source_links_activity (activity_id)",
                _fk("activity_source_links", "activity_id", "activities"),
                _fk("activity_source_links", "revision_id", "activity_revisions"),
            ],
        )
    )
    t.append(
        _table(
            "transfer_links",
            UUID_PK,
            [
                f"out_activity_id {ID} NOT NULL",
                f"in_activity_id {ID} NULL",
                # NULL-safe twin of in_activity_id: unmatched links dedupe too
                f"in_key {ID} GENERATED ALWAYS AS (COALESCE(in_activity_id, '')) "
                "STORED NOT NULL",
                "state ENUM('matched','unmatched','rejected') NOT NULL",
                "evidence JSON NOT NULL",  # ids only, never amounts or descriptions
                f"decision_id {ID} NULL",  # FS-012b reconciliation_decisions
            ],
            [
                "UNIQUE KEY uq_transfer_links (out_activity_id, in_key)",
                "CONSTRAINT ck_transfer_links_not_self CHECK "
                "(out_activity_id <> in_activity_id)",
                _fk("transfer_links", "out_activity_id", "activities"),
                _fk("transfer_links", "in_activity_id", "activities"),
            ],
        )
    )

    # 3.7 orders (D6, capability-gated; empty in M1) ----------------------------
    cols = _decs(
        ("total_quantity", UNITS),
        ("open_quantity", UNITS),
        ("filled_quantity", UNITS),
        ("canceled_quantity", UNITS),
        ("execution_price", PRICE),
        ("limit_price", PRICE),
        ("stop_price", PRICE),
    )
    t.append(
        _table(
            "order_observations",
            UUID_PK,
            [
                f"account_id {ID} NOT NULL",
                f"remote_order_key {SKEY} NOT NULL",
                "observed_revision INT NOT NULL",
                "status VARCHAR(32) NOT NULL",
                "action VARCHAR(32) NOT NULL",
                "order_type VARCHAR(32) NOT NULL",
                f"instrument_id {ID} NULL",
                *cols,
                f"placed_at {TS} NULL",
                f"updated_at_remote {TS} NULL",
                f"executed_at {TS} NULL",
                f"valid_as_of {TS} NOT NULL",
                f"observed_at {TS} NOT NULL",
                f"generation_id {ID} NULL",  # FS-012b canonical_generations
            ],
            [
                "UNIQUE KEY uq_order_observations "
                "(account_id, remote_order_key, observed_revision)",
                "INDEX idx_order_observations_asof "
                "(account_id, valid_as_of, observed_at)",
                _fk("order_observations", "account_id", "accounts"),
                _fk("order_observations", "instrument_id", "instruments"),
            ],
            states=(
                "total_quantity",
                "open_quantity",
                "filled_quantity",
                "canceled_quantity",
                "execution_price",
                "limit_price",
                "stop_price",
            ),
        )
    )
    cols = _decs(("units", UNITS), ("price", PRICE), ("fee", MONEY))
    t.append(
        _table(
            "execution_observations",
            ROWID,
            [
                f"order_observation_id {ID} NOT NULL",
                f"executed_at {TS} NOT NULL",
                *cols,
                f"source_ref {SKEY} NOT NULL",
            ],
            [
                "UNIQUE KEY uq_execution_observations "
                "(order_observation_id, executed_at, source_ref)",
                _fk(
                    "execution_observations",
                    "order_observation_id",
                    "order_observations",
                ),
            ],
            states=("units", "price", "fee"),
        )
    )
    t.append(
        _table(
            "lot_source_links",
            ROWID,
            [
                "lot_table ENUM('open','realized') NOT NULL",
                "lot_ref VARCHAR(64) NOT NULL",
                f"source_kind {SOURCE_KINDS} NOT NULL",
                f"source_key {SKEY} NOT NULL",
            ],
            ["UNIQUE KEY uq_lot_source_links (lot_table, source_key)"],
        )
    )
    return tuple(t)


TABLES = _build_tables()
TABLE_NAMES = tuple(t.name for t in TABLES)

# Children of a snapshot header: refused under a ``complete_empty`` header.
SNAPSHOT_CHILDREN = ("balances", "position_snapshots", "open_lot_snapshots")
# Committed evidence (data-model 1.3): no role holds UPDATE on these; the trigger
# is defence in depth. Its body reads no column, so the definer needs no SELECT.
# ``activities`` (status moves), ``realized_lots`` and ``transfer_links`` (status
# and state lifecycles not yet specified) are deliberately not listed.
IMMUTABLE_TABLES = (
    "account_snapshots",
    "balances",
    "position_snapshots",
    "open_lot_snapshots",
    "activity_revisions",
    "activity_source_links",
    "order_observations",
    "execution_observations",
    "lot_source_links",
)


def immutable_trigger(table: str) -> Table:
    """``BEFORE UPDATE`` trigger that refuses every update of ``table``."""
    return trigger(
        f"trg_{table}_bu",
        table,
        "UPDATE",
        f"    {signal(table + ' is committed evidence: rows are never updated')}",
    )


def _build_triggers() -> tuple[Table, ...]:
    t = [
        trigger(
            f"trg_{child}_empty_header",
            child,
            "INSERT",
            "    IF EXISTS (SELECT 1 FROM account_snapshots s "  # noqa: S608
            "WHERE s.id = NEW.snapshot_id AND s.completeness = 'complete_empty') "
            "THEN\n"
            f"        {signal('complete_empty snapshot header takes no rows')}\n"
            "    END IF;",
        )
        for child in SNAPSHOT_CHILDREN
    ]
    t += [immutable_trigger(table) for table in IMMUTABLE_TABLES]
    return tuple(t)


TRIGGERS = _build_triggers()

DB = "openbb_portfolio"

# The legacy importer seeds only what legacy carries (positions, activity, lots).
IMPORTER_TABLES = (
    "account_snapshots",
    "position_snapshots",
    "open_lot_snapshots",
    "realized_lots",
    "activities",
    "activity_revisions",
    "activity_source_links",
    "lot_source_links",
)


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): roles only; core grants the migrator."""
    return "\n".join(
        [
            "-- openbb_portfolio fact grants (FS-012a). Text only; owner applies "
            "after G2.",
            "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_publisher', "
            "'pdp_legacy_importer', 'pdp_owner_control', 'pdp_reader';",
        ]
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): per-table grants.

    No DELETE, no GRANT OPTION, no ``*.*``. The sync writer, FMP cache, AI service
    and widgets receive nothing on facts. The publisher appends facts and may move
    only ``activities.status`` / ``effective_revision_id``. ``pdp_migrator`` is the
    trigger definer and gets SELECT on exactly the (non-financial) columns the
    empty-header triggers read.
    """
    lines = [
        "-- openbb_portfolio fact per-table grants (FS-012a). Run AFTER --apply.",
        f"GRANT SELECT (id, completeness) ON {DB}.account_snapshots "
        "TO 'pdp_migrator';",
    ]
    for child in SNAPSHOT_CHILDREN:
        lines.append(f"GRANT SELECT (snapshot_id) ON {DB}.{child} TO 'pdp_migrator';")
    for table in TABLE_NAMES:
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_publisher';")
    lines.append(
        f"GRANT UPDATE (status, effective_revision_id) ON {DB}.activities "
        "TO 'pdp_publisher';"
    )
    for table in IMPORTER_TABLES:
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_legacy_importer';")
    for table in TABLE_NAMES:
        lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_owner_control';")
    for table in TABLE_NAMES:
        lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_reader';")
    return "\n".join(lines)


def grants_sql() -> str:
    """Both phases (roles, then per-table grants)."""
    return roles_sql() + "\n" + table_grants_sql()


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((CORE_NAME, CORE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
