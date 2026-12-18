"""Additive migration: erasure and lifecycle guard hardening (#1703, #1704).

DRY RUN by default; ``--apply`` opt-in (owner, after a backup). Runs AFTER
``portfolio_activity_lifecycle`` (#1683), which runs after
``portfolio_erasure_repoint`` (#1673). Two low-severity follow-ups of their
security reviews:

1. **A re-point never skips an effective revision (#1703).** The ledger's
   ``BEFORE INSERT`` guard (``trg_erasure_revision_repoints_bi``) accepted a
   walk that skips a revision some activity still names as its
   ``effective_revision_id``; the ``AFTER INSERT`` trigger then deleted it and
   left a dangling pointer (there is no FK on the pointer by design). The
   eraser's plan already refuses that case (``shared_activity_effective``);
   now the database does too. ``trg_erasure_revision_repoints_bi_v2`` keeps
   every check of v1 and adds this one (new first, then the old one dropped,
   so the ledger is never unguarded).
2. **A lifecycle row goes only with its revision (#1704).** The #1683 delete
   guard on ``activity_revision_lifecycles`` only checked that the revision is
   SnapTrade-derived, so ``pdp_eraser`` could delete a lifecycle row and keep
   the revision (fails closed, ``history_unavailable``). Now:

   * ``trg_activity_revisions_lifecycle_bd`` (``BEFORE DELETE`` on
     ``activity_revisions``, definer ``pdp_migrator``, created after the #1580
     revision guard so it runs after it) records the revision in
     ``erasure_revision_deletions``, deletes its lifecycle row and removes the
     record again, all inside the revision's own delete. It fires for the
     eraser's deletes and for the #1673 ledger trigger's.
   * ``trg_activity_revision_lifecycles_erase_bd_v2`` accepts a delete only
     while that record exists for the row's revision (and, as v1, the revision
     is SnapTrade-derived). The record never outlives the statement and no
     writer role holds any grant on its table, so the only way to delete a
     lifecycle row is to delete its revision, which the #1580 guard allows
     only for SnapTrade-derived revisions. Unlike a marker the eraser writes
     itself (rejected in #1673), ``pdp_eraser`` cannot forge it.
   * ``pdp_eraser`` loses ``DELETE`` on the lifecycle table (the eraser code no
     longer deletes those rows; it keeps column ``SELECT (owner_id,
     revision_id)`` for the plan and the counts).

Grants (text only, ``--emit-grants``; privileges.md "Erasure and lifecycle
guard hardening (#1703, #1704)"):

* ``pdp_migrator`` (trigger definer): ``SELECT, INSERT, DELETE`` on
  ``erasure_revision_deletions``; ``DELETE`` on the lifecycle table (it already
  holds SELECT there); column SELECT on what the triggers read
  (:data:`MIGRATOR_GUARD_COLUMNS`, every one also granted by an earlier
  migration and kept by the #1683 post-backfill revokes).
* ``pdp_eraser``: ``REVOKE IF EXISTS DELETE`` on the lifecycle table.

No ``GRANT OPTION``, no ``*.*``, no schema-wide grant.

The migrator account (the user the owner runs ``--apply`` as, holding
``pdp_migrator``) is not locked: it is owner-operated and used only for
applies. The owner may lock it between applies (``ACCOUNT LOCK``); triggers
still run as their definer.

**Order:** phase 1 (``--emit-grants=roles``), ``--apply``, phase 2
(``--emit-grants=tables``), then deploy the eraser code that no longer deletes
lifecycle rows itself. Between ``--apply`` and the deploy the old eraser's
lifecycle delete is refused by the v2 guard; new eraser code before
``--apply`` fails on the lifecycle FK (1451). Either way the erasure rolls
back (``incomplete``) and ``erasure_ledger --reapply --apply`` finishes it
after the deploy. Without phase 2 a revision delete fails with 1142 (the
definer cannot write the deletions table): erasure fails closed too.

    python -m portfolio_utils.portfolio_db.migrate_erasure_lifecycle_guard       # dry run
    python -m portfolio_utils.portfolio_db.migrate_erasure_lifecycle_guard --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_erasure_lifecycle_guard --apply
    python -m portfolio_utils.portfolio_db.migrate_erasure_lifecycle_guard --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the trigger DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608
# pylint: disable=protected-access

from __future__ import annotations

import sys

from . import migrate_erasure_repoint as _repoint
from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_activity_lifecycle import (
    MIGRATION_NAME as LIFECYCLE_NAME,
    MIGRATION_VERSION as LIFECYCLE_VERSION,
    TABLE as LIFECYCLES,
)
from .migrate_core import ID, TAIL
from .migrate_erasure import (
    DB,
    ROLE as ERASER_ROLE,
    _snap_revision,
)

MIGRATION_NAME = "portfolio_erasure_lifecycle_guard"
MIGRATION_VERSION = "1"
MIGRATOR_ROLE = "pdp_migrator"
REVISIONS = _repoint.REVISIONS
REPOINTS = _repoint.REPOINTS
DELETIONS = "erasure_revision_deletions"
REPOINT_BI_V1 = f"trg_{REPOINTS}_bi"
REPOINT_BI_V2 = f"trg_{REPOINTS}_bi_v2"
LIFECYCLE_BD_V1 = f"trg_{LIFECYCLES}_erase_bd"  # migrate_activity_lifecycle
LIFECYCLE_BD_V2 = f"trg_{LIFECYCLES}_erase_bd_v2"
REVISION_BD = f"trg_{REVISIONS}_lifecycle_bd"
EFFECTIVE_SKIPPED = f"{REPOINTS}: a skipped revision is an effective revision"
LIFECYCLE_REFUSED = f"{LIFECYCLES}: a row is deleted only with its revision"


def _repoint_insert_body() -> str:
    """v1's checks (unchanged text), then: no skipped revision is effective."""
    effective = (
        f"EXISTS ({_repoint._skipped_path()} SELECT 1 FROM p JOIN activities a "
        "ON a.effective_revision_id = p.id AND a.owner_id = NEW.owner_id)"
    )
    return (
        f"{_repoint._insert_body()}\n"
        f"    IF {effective} THEN\n"
        f"        {signal(EFFECTIVE_SKIPPED)}\n"
        "    END IF;"
    )


def _revision_delete_body() -> str:
    """Record the revision, delete its lifecycle row, remove the record."""
    where = "WHERE owner_id = OLD.owner_id AND revision_id = OLD.id"
    return (
        f"    INSERT INTO {DELETIONS} (revision_id, owner_id) "
        "VALUES (OLD.id, OLD.owner_id);\n"
        f"    DELETE FROM {LIFECYCLES} {where};\n"
        f"    DELETE FROM {DELETIONS} {where};"
    )


def _lifecycle_delete_body() -> str:
    marked = (
        f"EXISTS (SELECT 1 FROM {DELETIONS} d WHERE d.revision_id = "
        "OLD.revision_id AND d.owner_id = OLD.owner_id)"
    )
    return (
        f"    IF NOT {marked} OR NOT {_snap_revision('OLD.revision_id')} THEN\n"
        f"        {signal(LIFECYCLE_REFUSED)}\n"
        "    END IF;"
    )


TABLES: tuple[Table, ...] = (
    Table(
        DELETIONS,
        f"CREATE TABLE IF NOT EXISTS {DELETIONS} (\n"
        f"    revision_id {ID} NOT NULL PRIMARY KEY,\n"
        f"    owner_id {ID} NOT NULL\n"
        f") {TAIL}",
    ),
)
# created first (each v2 before its v1 is dropped)
TRIGGERS: tuple[Table, ...] = (
    trigger(REPOINT_BI_V2, REPOINTS, "INSERT", _repoint_insert_body()),
    trigger(REVISION_BD, REVISIONS, "DELETE", _revision_delete_body()),
    trigger(LIFECYCLE_BD_V2, LIFECYCLES, "DELETE", _lifecycle_delete_body()),
)
DROPS: tuple[Table, ...] = tuple(
    Table(f"drop {old}", f"DROP TRIGGER IF EXISTS {old}")
    for old in (REPOINT_BI_V1, LIFECYCLE_BD_V1)
)

# What the triggers read as their definer (pdp_migrator), column by column.
MIGRATOR_GUARD_COLUMNS: dict[str, tuple[str, ...]] = {
    **_repoint.MIGRATOR_GUARD_COLUMNS,  # v1's checks, kept in v2
    "activities": ("owner_id", "effective_revision_id"),
    LIFECYCLES: ("owner_id", "revision_id"),
    DELETIONS: ("owner_id", "revision_id"),
}


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the roles exist from ``portfolio_erasure``."""
    return (
        "-- openbb_portfolio erasure and lifecycle guard hardening (#1703, #1704). "
        "Text only; owner applies after review.\n"
        f"CREATE ROLE IF NOT EXISTS '{ERASER_ROLE}', '{MIGRATOR_ROLE}';"
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): the definer's grants, the eraser's revoke."""
    lines = [
        "-- openbb_portfolio erasure and lifecycle guard hardening grants (#1703, "
        "#1704). Run AFTER --apply.",
        "-- the revision delete trigger records the revision while it deletes its "
        "lifecycle row (no other role gets any grant on the record table)",
        f"GRANT SELECT, INSERT, DELETE ON {DB}.{DELETIONS} TO '{MIGRATOR_ROLE}';",
        f"GRANT DELETE ON {DB}.{LIFECYCLES} TO '{MIGRATOR_ROLE}';",
        "-- trigger definer reads exactly these columns",
    ]
    for table, cols in MIGRATOR_GUARD_COLUMNS.items():
        if table == DELETIONS:
            continue  # table SELECT above
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{MIGRATOR_ROLE}';"
        )
    lines += [
        "-- the eraser no longer deletes lifecycle rows (its column SELECT stays)",
        f"REVOKE IF EXISTS DELETE ON {DB}.{LIFECYCLES} FROM '{ERASER_ROLE}' "
        "IGNORE UNKNOWN USER;",
    ]
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS, *DROPS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((LIFECYCLE_NAME, LIFECYCLE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
