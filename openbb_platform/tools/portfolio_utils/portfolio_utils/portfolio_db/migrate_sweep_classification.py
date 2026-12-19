"""Additive migration: owner-approved sweep classification (#1634).

Adds the append-only table ``sweep_classifications``: the owner's statement
that one instrument of one account is (``counted_in_cash='yes'``) or is not
(``'no'``) already inside that account's cash balance, from ``effective_from``
(a market day) on. ``'unresolved'`` withdraws an earlier classification from
its date. Granularity (owner decision G2 default, #1624): per account **and**
instrument, effective-dated. The newest ``effective_from`` on or before the
holdings' market day wins; on the same day the later ``decided_at``.

* **One row per decision**: owner, account, instrument, value, date, the
  channel (``owner_session``), a SHA-256 over all of them and the decision
  time. No amounts, no labels, no symbols.
* **Append-only**: ``trg_sweep_classifications_bu`` / ``_bd`` refuse every
  UPDATE and DELETE, for every account. A change is a new row.
* **Least privilege** (phase 2): ``pdp_owner_control`` (the import wizard's
  owner route, owner session + CSRF) gets SELECT and a column-restricted INSERT
  on exactly the columns :mod:`portfolio_utils.portfolio_db.sweep_classification`
  writes, plus column SELECT on ``accounts (id, owner_id, lifecycle)`` and
  ``instruments (id, owner_id)`` for its existence checks. ``pdp_reader`` gets
  SELECT (the #1572 resolver via the advisor reader, and the PM canonical
  reader). No UPDATE, DELETE, LOCK TABLES, GRANT OPTION or ``*.*``.

Until phase 2 is applied the readers fail closed: a classification they cannot
read is no classification, so ``sweep_unresolved`` stays (never a guess), and
the owner route answers 503 / fails with 1142.

DRY RUN by default. Runs AFTER ``portfolio_facts`` (``requires``; the table
references ``accounts`` and ``instruments``). The triggers are
``information_schema``-guarded, so a re-run is a no-op. Never targets
``openbb_fmp_cache_test`` (refused by name, as every portfolio_db migration).

Apply order (owner; PDP_PORTFOLIO_DB_* set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_sweep_classification   # dry run
    python -m portfolio_utils.portfolio_db.migrate_sweep_classification --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_sweep_classification --apply
    python -m portfolio_utils.portfolio_db.migrate_sweep_classification --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import ID, TS
from .migrate_facts import (
    HASH,
    MIGRATION_NAME as FACTS_NAME,
    MIGRATION_VERSION as FACTS_VERSION,
    UUID_PK,
    _fk,
    _table,
)

MIGRATION_NAME = "portfolio_sweep_classification"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = "sweep_classifications"
WRITER_ROLE = "pdp_owner_control"
READER_ROLE = "pdp_reader"
VALUES = ("yes", "no", "unresolved")
CHANNELS = ("owner_session",)

# Exactly what sweep_classification.record_classification inserts.
INSERT_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "instrument_id",
    "counted_in_cash",
    "effective_from",
    "decided_by",
    "channel",
    "decision_sha256",
    "decided_at",
)
# Column SELECTs the writer's existence checks read (ids and lifecycle only).
WRITER_READ_COLUMNS: dict[str, tuple[str, ...]] = {
    "accounts": ("id", "owner_id", "lifecycle"),
    "instruments": ("id", "owner_id"),
}


def _enum(values: tuple[str, ...]) -> str:
    return "ENUM(" + ", ".join(f"'{v}'" for v in values) + ")"


def _build() -> tuple[Table, ...]:
    table = _table(
        TABLE,
        UUID_PK,
        [
            f"account_id {ID} NOT NULL",
            f"instrument_id {ID} NOT NULL",
            f"counted_in_cash {_enum(VALUES)} NOT NULL",
            "effective_from DATE NOT NULL",
            "decided_by ENUM('owner') NOT NULL",
            f"channel {_enum(CHANNELS)} NOT NULL",
            f"decision_sha256 {HASH} NOT NULL",
            f"decided_at {TS} NOT NULL",
        ],
        [
            f"UNIQUE KEY uq_{TABLE}_sha (owner_id, decision_sha256)",
            f"INDEX idx_{TABLE}_lookup "
            "(owner_id, account_id, instrument_id, effective_from)",
            _fk(TABLE, "account_id", "accounts"),
            _fk(TABLE, "instrument_id", "instruments"),
        ],
    )
    msg = f"{TABLE} is append-only: classifications are never changed or removed"
    triggers = tuple(
        trigger(f"trg_{TABLE}_b{event[0].lower()}", TABLE, event, f"    {signal(msg)}")
        for event in ("UPDATE", "DELETE")
    )
    return (table, *triggers)


TABLES = _build()


def roles_sql() -> str:
    """Phase 1 text: no new role (``pdp_owner_control`` and ``pdp_reader`` exist)."""
    return (
        "-- openbb_portfolio sweep classification (#1634). Text only; owner applies.\n"
        f"CREATE ROLE IF NOT EXISTS '{WRITER_ROLE}', '{READER_ROLE}';"
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``: who may record and who may read."""
    lines = [
        "-- openbb_portfolio sweep classification grants (#1634). Run AFTER --apply.",
        "-- the owner route records append-only rows (triggers refuse UPDATE/DELETE)",
        f"GRANT SELECT ON {DB}.{TABLE} TO '{WRITER_ROLE}';",
        f"GRANT INSERT ({', '.join(INSERT_COLUMNS)}) ON {DB}.{TABLE} "
        f"TO '{WRITER_ROLE}';",
        "-- existence checks: ids and lifecycle only, never an amount",
    ]
    for table, cols in WRITER_READ_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{WRITER_ROLE}';"
        )
    lines += [
        "-- the #1572 resolver (advisor reader) and the PM canonical reader",
        f"GRANT SELECT ON {DB}.{TABLE} TO '{READER_ROLE}';",
    ]
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((FACTS_NAME, FACTS_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
