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

   * the lifecycle table's revision FK becomes ``ON DELETE CASCADE``
     (:data:`FK_CASCADE` replaces :data:`FK_RESTRICT` in ONE ``ALTER TABLE``,
     atomic on MySQL 8: a failure leaves the old FK in place). Deleting a
     revision removes its lifecycle row inside the same row operation; the
     #1580 revision guard still accepts only SnapTrade-derived revisions.
     When the revision delete fails (a RESTRICT FK from
     ``activity_source_links`` or a successor's ``supersedes_revision_id``,
     1451), InnoDB undoes the cascade with it, also under ``DELETE IGNORE``
     (which only turns the 1451 into a warning): revision and lifecycle row
     both stay. A trigger-based delete could not promise that (#1704 review
     F1: the trigger's delete survived the skipped row).
   * ``trg_activity_revision_lifecycles_erase_bd_v2`` refuses EVERY direct
     delete on the lifecycle table (1644, for any role). Cascaded deletes do
     not fire triggers, so the cascade is the only way a lifecycle row goes.
     A ``SIGNAL`` is never downgraded by ``IGNORE``.
   * ``pdp_eraser`` loses ``DELETE`` on the lifecycle table (the eraser code
     no longer deletes those rows; the cascade needs no privilege on the
     child table; it keeps column ``SELECT (owner_id, revision_id)`` for the
     plan and the counts).

Grants (text only, ``--emit-grants``; privileges.md "Erasure and lifecycle
guard hardening (#1703, #1704)"):

* ``pdp_migrator`` (trigger definer): column SELECT on what the re-point
  guard reads (:data:`MIGRATOR_GUARD_COLUMNS`, every one also granted by an
  earlier migration and kept by the #1683 post-backfill revokes). The
  lifecycle guard reads nothing. The FK swap needs only the migrator's
  schema-level ``ALTER`` and ``REFERENCES`` (no ``INSERT`` on the table, so it
  also applies after the #1683 ``--emit-revokes``).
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
``--apply`` fails on the RESTRICT FK (1451). Either way the erasure rolls
back (``incomplete``) and ``erasure_ledger --reapply --apply`` finishes it
after the deploy. Phase 2 only revokes: the new eraser works without it.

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
from ._migrate import Migration, Table, fk_guard, run_migration, signal, trigger
from .migrate_activity_lifecycle import (
    MIGRATION_NAME as LIFECYCLE_NAME,
    MIGRATION_VERSION as LIFECYCLE_VERSION,
    TABLE as LIFECYCLES,
)
from .migrate_erasure import (
    DB,
    ROLE as ERASER_ROLE,
)

MIGRATION_NAME = "portfolio_erasure_lifecycle_guard"
MIGRATION_VERSION = "1"
MIGRATOR_ROLE = "pdp_migrator"
REVISIONS = _repoint.REVISIONS
REPOINTS = _repoint.REPOINTS
REPOINT_BI_V1 = f"trg_{REPOINTS}_bi"
REPOINT_BI_V2 = f"trg_{REPOINTS}_bi_v2"
LIFECYCLE_BD_V1 = f"trg_{LIFECYCLES}_erase_bd"  # migrate_activity_lifecycle
LIFECYCLE_BD_V2 = f"trg_{LIFECYCLES}_erase_bd_v2"
FK_RESTRICT = f"fk_{LIFECYCLES}_revision_id"  # migrate_activity_lifecycle
FK_CASCADE = f"fk_{LIFECYCLES}_revision_cascade"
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


# No new table: the lifecycle row goes by the FK cascade alone.
TABLES: tuple[Table, ...] = ()
# created first (each v2 before its v1 is dropped)
TRIGGERS: tuple[Table, ...] = (
    trigger(REPOINT_BI_V2, REPOINTS, "INSERT", _repoint_insert_body()),
    # cascaded deletes do not fire triggers: every direct delete is refused
    trigger(LIFECYCLE_BD_V2, LIFECYCLES, "DELETE", f"    {signal(LIFECYCLE_REFUSED)}"),
)
# One statement (atomic DDL): MySQL refuses re-adding the dropped name in the
# same ALTER (1826), hence the new name. Skipped once the cascade FK exists.
FOREIGN_KEYS: tuple[Table, ...] = (
    Table(
        FK_CASCADE,
        f"ALTER TABLE {LIFECYCLES} DROP FOREIGN KEY {FK_RESTRICT}, "
        f"ADD CONSTRAINT {FK_CASCADE} FOREIGN KEY (owner_id, revision_id) "
        f"REFERENCES {REVISIONS} (owner_id, id) ON DELETE CASCADE",
        fk_guard(LIFECYCLES, FK_CASCADE),
    ),
)
DROPS: tuple[Table, ...] = tuple(
    Table(f"drop {old}", f"DROP TRIGGER IF EXISTS {old}")
    for old in (REPOINT_BI_V1, LIFECYCLE_BD_V1)
)

# What the triggers read as their definer (pdp_migrator), column by column.
MIGRATOR_GUARD_COLUMNS: dict[str, tuple[str, ...]] = {
    **_repoint.MIGRATOR_GUARD_COLUMNS,  # v1's checks, kept in v2
    "activities": ("owner_id", "effective_revision_id"),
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
        "-- trigger definer reads exactly these columns",
    ]
    for table, cols in MIGRATOR_GUARD_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{MIGRATOR_ROLE}';"
        )
    lines += [
        "-- lifecycle rows go only by the FK cascade of their revision's delete "
        "(no privilege needed); the eraser keeps its column SELECT",
        f"REVOKE IF EXISTS DELETE ON {DB}.{LIFECYCLES} FROM '{ERASER_ROLE}' "
        "IGNORE UNKNOWN USER;",
    ]
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS, *FOREIGN_KEYS, *DROPS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((LIFECYCLE_NAME, LIFECYCLE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
