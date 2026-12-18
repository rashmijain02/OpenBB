"""Additive migration: ``reconciliation_decisions`` rows are never deleted (#1626).

``migrate_owner_decisions`` (#1571) refuses every UPDATE of a decision, and no
role holds DELETE on the table, so decisions were append-only by grant only.
This migration adds ``trg_reconciliation_decisions_immutable_bd``, a
``BEFORE DELETE`` trigger that refuses every delete, for every account
(``pdp_migrator``, an admin, root): an owner hold, rejection or approval, and
the automatic rows the publishers check, can never be removed to let a held
candidate publish or to drop the record of an approval.

**Erasure is not affected.** ``pdp_eraser`` (FS-039 #1580, #1637) deletes only
the SnapTrade-derived canonical tables of ``migrate_erasure.ERASER_DELETE_TABLES``;
``reconciliation_decisions`` is not among them and the eraser holds no DELETE
on it. A decision holds no amount, quantity, symbol or label: only a
content-addressed ref (``snapshot:``/``activity:`` hash, or the #1611
``snaptrade:`` source-account key), classes, outcome, epoch and the reviewed
hash, so it stays as the audit record of what was decided. The tables that
reference a decision (``activity_source_links``, ``transfer_links``,
``account_source_links``, ``ingest_receipts``, ``account_mapping_decisions``)
are children: deleting them never touches the decision. Foreign keys into the
table use the default ``RESTRICT``, so no cascade can remove a decision either
(a cascade would bypass the trigger). If an erasure ever has to remove
decisions, the trigger must allow exactly that case (SnapTrade-only rows with
an erasure mark or tombstone), as the ``migrate_erasure_hardening`` guards do.

``TRUNCATE`` and ``DROP`` are DDL and bypass row triggers; no runtime role has
either. The trigger body reads no column, so the definer needs no new grant
and there is no ``--emit-grants`` text.

DRY RUN by default. Runs AFTER ``portfolio_owner_decisions`` (``requires``),
which created the matching UPDATE trigger. The trigger is
``information_schema``-guarded, so a re-run is a no-op::

    python -m portfolio_utils.portfolio_db.migrate_decision_immutability          # dry run
    python -m portfolio_utils.portfolio_db.migrate_decision_immutability --apply
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, run_migration, signal, trigger
from .migrate_owner_decisions import (
    MIGRATION_NAME as OWNER_DECISIONS_NAME,
    MIGRATION_VERSION as OWNER_DECISIONS_VERSION,
    TABLE,
)

MIGRATION_NAME = "portfolio_decision_immutability"
MIGRATION_VERSION = "1"
DELETE_TRIGGER = "trg_reconciliation_decisions_immutable_bd"

TABLES = (
    trigger(
        DELETE_TRIGGER,
        TABLE,
        "DELETE",
        f"    {signal('decisions are append-only: rows are never deleted')}",
    ),
)

MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    requires=((OWNER_DECISIONS_NAME, OWNER_DECISIONS_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
