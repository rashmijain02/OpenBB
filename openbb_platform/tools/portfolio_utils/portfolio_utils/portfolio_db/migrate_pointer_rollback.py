"""Additive migration: owner-approved pointer rollback (#1640, PRD 21 step 3).

Adds the append-only decision table ``pointer_rollback_decisions`` and the
narrow role ``pdp_pointer_rollback`` that
:mod:`portfolio_utils.portfolio_db.publish.pointer_rollback` runs as (the
import wizard's owner route and the operator CLI, ``PDP_POINTER_ROLLBACK_DB_*``).

* **One row per rollback**: owner, account, resource, the generation that was
  effective (``from_*``) and the earlier accepted generation made effective
  (``to_*``), the target's source kind and its previous ``superseded_at``
  (the only value the move overwrites), the channel (``owner_session`` or
  ``operator_cli``), the owner's reason, a SHA-256 over all of them and the
  decision time. No amounts, no labels.
* **Append-only**: ``trg_pointer_rollback_decisions_bu`` / ``_bd`` refuse every
  UPDATE and DELETE (the role has neither privilege either). The generation ids
  carry **no** foreign key: erasure (#1580) may later delete a SnapTrade
  generation a decision names, and the decision stays as audit (ids only).
* **Least privilege** (phase 2): SELECT, INSERT on the decision table; SELECT
  and column UPDATE ``(effective_marker, superseded_at)`` on
  ``canonical_generations`` (the locking reads ``FOR UPDATE`` need both); column
  SELECT on the receipt, snapshot-header, decision, tombstone, binding and
  source-link columns the checks read (ids, states, source kinds; never an
  amount), read ``FOR SHARE`` where the publishers do, and ``accounts``
  ``(id, owner_id, masked_label)`` for the owner's account picker (#1716;
  re-run ``--emit-grants=tables`` to add it). No
  DELETE, no table UPDATE, no LOCK TABLES, no GRANT OPTION, no ``*.*``.

DRY RUN by default. Runs AFTER ``portfolio_erasure_hardening`` (``requires``;
the role reads ``erasure_tombstones`` and ``erasure_ledger_anchors``), which
itself runs after ``portfolio_erasure`` and ``portfolio_publication``.
The triggers are ``information_schema``-guarded, so a re-run is a no-op.

Apply order (owner; PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_pointer_rollback              # dry run
    python -m portfolio_utils.portfolio_db.migrate_pointer_rollback --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_pointer_rollback --apply
    python -m portfolio_utils.portfolio_db.migrate_pointer_rollback --emit-grants=tables

then create the rollback user with ``pdp_pointer_rollback`` as its default
role. Until phase 2 is applied the rollback route answers 503 (no settings) or
fails closed (1142/1143); nothing else depends on this migration.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_connector_guards import PUBLISHER_LINK_COLUMNS
from .migrate_core import ID, SOURCE_KINDS, TS
from .migrate_erasure_hardening import (
    ANCHORS,
    MIGRATION_NAME as HARDENING_NAME,
    MIGRATION_VERSION as HARDENING_VERSION,
)
from .migrate_facts import HASH, UUID_PK, _fk, _table

MIGRATION_NAME = "portfolio_pointer_rollback"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
ROLE = "pdp_pointer_rollback"
TABLE = "pointer_rollback_decisions"
CHANNELS = ("owner_session", "operator_cli")
REASON_MAX = 500

# Exactly what publish/pointer_rollback.py inserts.
INSERT_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "resource",
    "from_generation_id",
    "from_generation_no",
    "to_generation_id",
    "to_generation_no",
    "to_source_kind",
    "to_prior_superseded_at",
    "decided_by",
    "channel",
    "reason",
    "decision_sha256",
    "decided_at",
)
# Column SELECTs the rollback checks read (ids, states, kinds; no amounts).
READ_COLUMNS: dict[str, tuple[str, ...]] = {
    "ingest_receipts": ("id", "owner_id", "source_kind", "status", "approval_ref"),
    # the chain listing's LEFT JOIN only (completeness and row count)
    "account_snapshots": ("id", "owner_id", "completeness", "row_count"),
    "reconciliation_decisions": (
        "id",
        "owner_id",
        "candidate_ref",
        "outcome",
        "decided_by",
        "discrepancy_class",
    ),
    "erasure_tombstones": ("id", "owner_id", "provider", "binding_id"),
    # #1637: the publishers' erasure fence (reused for SnapTrade targets) also
    # reads the ledger tail anchor FOR SHARE
    ANCHORS: ("owner_id", "entry_count", "tail_sha256"),
    # erasure fence (binding ids) and the connector fence (state, PRD 21 1-2)
    "connector_bindings": ("id", "owner_id", "provider", "state"),
    # connector fence: is the account's SnapTrade link still included?
    "account_source_links": PUBLISHER_LINK_COLUMNS,
    # the owner's rollback account picker (#1716): ids and masked labels only
    "accounts": ("id", "owner_id", "masked_label"),
}


def _build() -> tuple[Table, ...]:
    channels = ", ".join(f"'{c}'" for c in CHANNELS)
    table = _table(
        TABLE,
        UUID_PK,
        [
            f"account_id {ID} NOT NULL",
            "resource ENUM('positions','balances') NOT NULL",
            f"from_generation_id {ID} NOT NULL",
            "from_generation_no BIGINT UNSIGNED NOT NULL",
            f"to_generation_id {ID} NOT NULL",
            "to_generation_no BIGINT UNSIGNED NOT NULL",
            f"to_source_kind {SOURCE_KINDS} NOT NULL",
            f"to_prior_superseded_at {TS} NULL",
            "decided_by ENUM('owner') NOT NULL",
            f"channel ENUM({channels}) NOT NULL",
            f"reason VARCHAR({REASON_MAX}) NOT NULL",
            f"decision_sha256 {HASH} NOT NULL",
            f"decided_at {TS} NOT NULL",
        ],
        [
            f"UNIQUE KEY uq_{TABLE}_sha (owner_id, decision_sha256)",
            f"INDEX idx_{TABLE}_chain (owner_id, account_id, resource, decided_at)",
            f"CONSTRAINT ck_{TABLE}_moves CHECK "
            "(from_generation_id <> to_generation_id "
            "AND to_generation_no < from_generation_no)",
            f"CONSTRAINT ck_{TABLE}_reason CHECK (CHAR_LENGTH(TRIM(reason)) > 0)",
            _fk(TABLE, "account_id", "accounts"),
        ],
    )
    msg = f"{TABLE} is append-only: decisions are never changed or removed"
    triggers = tuple(
        trigger(f"trg_{TABLE}_b{event[0].lower()}", TABLE, event, f"    {signal(msg)}")
        for event in ("UPDATE", "DELETE")
    )
    return (table, *triggers)


TABLES = _build()


def roles_sql() -> str:
    """Phase 1 text: the narrow rollback role."""
    return (
        "-- openbb_portfolio pointer rollback role (#1640). Text only; owner applies.\n"
        f"CREATE ROLE IF NOT EXISTS '{ROLE}';"
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``: what the rollback path may read and move."""
    lines = [
        "-- openbb_portfolio pointer rollback grants (#1640). Run AFTER --apply.",
        "-- append-only decision rows (triggers refuse UPDATE and DELETE)",
        f"GRANT SELECT, INSERT ON {DB}.{TABLE} TO '{ROLE}';",
        "-- the pointer: locking reads FOR UPDATE need SELECT plus this column UPDATE",
        f"GRANT SELECT ON {DB}.canonical_generations TO '{ROLE}';",
        f"GRANT UPDATE (effective_marker, superseded_at) ON "
        f"{DB}.canonical_generations TO '{ROLE}';",
        "-- acceptance, erasure and fence checks: ids, states and kinds only",
    ]
    for table, cols in READ_COLUMNS.items():
        lines.append(f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{ROLE}';")
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((HARDENING_NAME, HARDENING_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
