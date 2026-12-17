"""Additive migration: erasure hardening (#1637, follow-up of FS-039 #1580).

DRY RUN by default; ``--apply`` opt-in (owner, after a backup). Runs AFTER
``portfolio_erasure``. Two fixes from the independent #1580 review:

1. **Activity delete guards require a SnapTrade link.** The ``portfolio_erasure``
   guards on ``activities``, ``transfer_links`` and ``privacy_classifications``
   (subject ``activities``) only checked that no *non*-SnapTrade source link was
   left, so an activity with no source link at all was deletable by
   ``pdp_eraser``. The new guards (``trg_<table>_erase_bd_v2``) require that a
   SnapTrade link exists *and* no other link exists.

   ``activities`` rows are deleted last (their links and revisions reference
   them), when the links are already gone. So the eraser first records each
   activity it will delete in ``erasure_activity_marks``; a ``BEFORE INSERT``
   trigger accepts a mark only while the activity has a SnapTrade link and no
   other link. The ``activities`` guard then requires a mark (and still no
   other link). The mark is removed with the activity (``ON DELETE CASCADE``).
   The new guards are created first, then the old ones are dropped, so no
   moment exists without a guard.

2. **Erasure ledger tail anchor.** ``erasure_ledger_anchors`` holds, per owner,
   the entry count and chain hash of the tombstone ledger as of the owner's
   last erasure; the eraser writes it in the erasure transaction. Every fence
   requires the ledger file to extend it (``erasure_ledger.anchor_refusal``),
   so a truncated, rolled-back or replaced ledger fails closed. A ``BEFORE
   UPDATE`` trigger lets the anchor only move forward; ``BEFORE DELETE``
   refuses always.

Grants (text only, ``--emit-grants``; privileges.md "Erasure hardening (#1637)"):

* ``pdp_eraser``: ``INSERT`` and column ``SELECT (owner_id, activity_id)`` on the
  marks; ``INSERT``, column ``SELECT (owner_id, entry_count, tail_sha256)`` and
  column ``UPDATE (entry_count, tail_sha256, anchored_at)`` on the anchors (the
  ``SELECT ... FOR UPDATE`` needs SELECT plus a column UPDATE grant). No DELETE.
* ``pdp_publisher``, ``pdp_sync_writer``, ``pdp_owner_control``: column
  ``SELECT (owner_id, entry_count, tail_sha256)`` on the anchors (the fences).
* ``pdp_migrator`` (trigger definer): column SELECT on what the triggers read.

No ``GRANT OPTION``, no ``*.*``, no schema-wide grant, no ``LOCK TABLES``.

**Order:** phase 1 (``--emit-grants=roles``), ``--apply``, phase 2
(``--emit-grants=tables``), then deploy the code that reads and writes the
anchor. Code deployed before the migration fails closed at every fence
(1146/1142) and erasure refuses; nothing is erased or published in between.

* Do not run an erasure between ``--apply`` and the code deploy. The old code
  does not mark activities, so the v2 ``activities`` guard refuses its deletes:
  the erasure rolls back and reports ``incomplete`` (the ledger line is
  written, the fence stays closed). ``erasure_ledger --reapply --apply`` after
  the deploy finishes it.
* ``--apply`` without the phase-2 (table) grants makes the guarded deletes
  fail closed: ``pdp_eraser`` cannot lock the anchor or insert a mark (1142)
  and the ``activities`` guard's definer cannot read the marks (1142/1143), so
  every erasure rolls back until phase 2 is applied.

    python -m portfolio_utils.portfolio_db.migrate_erasure_hardening       # dry run
    python -m portfolio_utils.portfolio_db.migrate_erasure_hardening --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_erasure_hardening --apply
    python -m portfolio_utils.portfolio_db.migrate_erasure_hardening --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the trigger DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import ID, TS, fk
from .migrate_erasure import (
    DB,
    MIGRATION_NAME as ERASURE_NAME,
    MIGRATION_VERSION as ERASURE_VERSION,
    READ_ROLES,
    ROLE,
    SNAP,
    _snap_revision,
    _snap_snapshot,
)
from .migrate_facts import UUID_PK, _table

MIGRATION_NAME = "portfolio_erasure_hardening"
MIGRATION_VERSION = "1"
MARKS = "erasure_activity_marks"
ANCHORS = "erasure_ledger_anchors"
ANCHOR_COLUMNS = ("owner_id", "entry_count", "tail_sha256")
MARK_COLUMNS = ("owner_id", "activity_id")
# portfolio_erasure guards replaced here (new names first, then the old dropped)
REPLACED_GUARDS = ("activities", "transfer_links", "privacy_classifications")


def _build_tables() -> tuple[Table, ...]:
    return (
        _table(
            MARKS,
            UUID_PK,
            [f"activity_id {ID} NOT NULL"],
            [
                f"UNIQUE KEY uq_{MARKS}_activity (owner_id, activity_id)",
                # the mark goes with its activity (no DELETE grant needed)
                fk(MARKS, "activity_id", "activities") + " ON DELETE CASCADE",
            ],
        ),
        _table(
            ANCHORS,
            UUID_PK,
            [
                "entry_count INT UNSIGNED NOT NULL",
                "tail_sha256 CHAR(64) CHARACTER SET ascii NOT NULL",
                f"anchored_at {TS} NOT NULL",
            ],
            [f"UNIQUE KEY uq_{ANCHORS}_owner (owner_id)"],
        ),
    )


def _link(activity_ref: str, snap: bool) -> str:
    """Return SQL: the activity has a (non-)SnapTrade source link."""
    op = "=" if snap else "<>"
    return (
        "EXISTS (SELECT 1 FROM activity_source_links l "
        f"WHERE l.activity_id = {activity_ref} AND l.source_kind {op} {SNAP})"
    )


def snap_only(activity_ref: str) -> str:
    """Return SQL: a SnapTrade link exists and no other source link does."""
    return f"({_link(activity_ref, True)} AND NOT {_link(activity_ref, False)})"


def _marked(activity_ref: str, owner_ref: str) -> str:
    return (
        f"EXISTS (SELECT 1 FROM {MARKS} k WHERE k.activity_id = {activity_ref} "
        f"AND k.owner_id = {owner_ref})"
    )


# table -> condition that must hold for a row to be deletable
DELETE_GUARDS: dict[str, str] = {
    "activities": (
        f"{_marked('OLD.id', 'OLD.owner_id')} AND NOT {_link('OLD.id', False)}"
    ),
    # deleted before activity_source_links: the links are still there
    "transfer_links": (
        f"{snap_only('OLD.out_activity_id')} OR "
        f"(OLD.in_activity_id IS NOT NULL AND {snap_only('OLD.in_activity_id')})"
    ),
    # as portfolio_erasure, except an activity subject needs a SnapTrade link
    "privacy_classifications": (
        f"(OLD.subject_table = 'account_snapshots' AND "
        f"{_snap_snapshot('OLD.subject_ref')}) OR "
        f"(OLD.subject_table = 'activity_revisions' AND "
        f"{_snap_revision('OLD.subject_ref')}) OR "
        f"(OLD.subject_table = 'activities' AND {snap_only('OLD.subject_ref')})"
    ),
}


def guard_name(table: str) -> str:
    """Name of the #1637 delete guard on ``table``."""
    return f"trg_{table}_erase_bd_v2"


def _build_triggers() -> tuple[Table, ...]:
    guards = tuple(
        trigger(
            guard_name(table),
            table,
            "DELETE",
            f"    IF NOT ({cond}) THEN\n"
            f"        {signal(f'{table}: only SnapTrade-derived rows can be erased')}"
            "\n    END IF;",
        )
        for table, cond in DELETE_GUARDS.items()
    )
    mark_msg = "erasure_activity_marks: only SnapTrade-only activities can be marked"
    anchor_msg = "erasure_ledger_anchors only moves forward and is never removed"
    return (
        trigger(
            f"trg_{MARKS}_bi",
            MARKS,
            "INSERT",
            f"    IF NOT {snap_only('NEW.activity_id')} THEN\n"
            f"        {signal(mark_msg)}\n    END IF;",
        ),
        trigger(f"trg_{MARKS}_bu", MARKS, "UPDATE", f"    {signal(mark_msg)}"),
        trigger(
            f"trg_{ANCHORS}_bu",
            ANCHORS,
            "UPDATE",
            "    IF NEW.owner_id <> OLD.owner_id OR NEW.entry_count < OLD.entry_count"
            " OR (NEW.entry_count = OLD.entry_count AND NEW.tail_sha256 <>"
            " OLD.tail_sha256) THEN\n"
            f"        {signal(anchor_msg)}\n    END IF;",
        ),
        trigger(f"trg_{ANCHORS}_bd", ANCHORS, "DELETE", f"    {signal(anchor_msg)}"),
        *guards,
    )


def _drop_old_guards() -> tuple[Table, ...]:
    # idempotent (IF EXISTS); runs after the v2 guards exist
    return tuple(
        Table(
            f"drop trg_{table}_erase_bd",
            f"DROP TRIGGER IF EXISTS trg_{table}_erase_bd",
        )
        for table in REPLACED_GUARDS
    )


TABLES = _build_tables()
TRIGGERS = _build_triggers()
DROPS = _drop_old_guards()

# What the triggers read as their definer (pdp_migrator), column by column.
MIGRATOR_GUARD_COLUMNS: dict[str, tuple[str, ...]] = {
    "activity_source_links": ("activity_id", "source_kind"),
    "activities": ("id", "owner_id"),
    MARKS: ("owner_id", "activity_id"),
    ANCHORS: ANCHOR_COLUMNS,
    "transfer_links": ("out_activity_id", "in_activity_id"),
    "privacy_classifications": ("subject_table", "subject_ref"),
    "account_snapshots": ("id", "source_kind"),
    "activity_revisions": ("id", "generation_id"),
    "canonical_generations": ("id", "receipt_id", "snapshot_id"),
    "ingest_receipts": ("id", "source_kind"),
}


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the roles exist from ``portfolio_erasure``."""
    return (
        "-- openbb_portfolio erasure hardening (#1637). Text only; owner applies "
        "after review.\n"
        f"CREATE ROLE IF NOT EXISTS '{ROLE}', 'pdp_migrator', 'pdp_publisher', "
        "'pdp_sync_writer', 'pdp_owner_control';"
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): marks and anchor grants, column by column."""
    anchor_cols = ", ".join(ANCHOR_COLUMNS)
    lines = [
        "-- openbb_portfolio erasure hardening per-table grants (#1637). Run AFTER "
        "--apply.",
        f"GRANT SELECT ({', '.join(MARK_COLUMNS)}), INSERT ON {DB}.{MARKS} "
        f"TO '{ROLE}';",
        f"GRANT SELECT ({anchor_cols}), INSERT, UPDATE (entry_count, tail_sha256, "
        f"anchored_at) ON {DB}.{ANCHORS} TO '{ROLE}';",
        "-- trigger definer reads exactly these columns",
    ]
    for table, cols in MIGRATOR_GUARD_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO 'pdp_migrator';"
        )
    lines.append("-- fences read the anchor by column")
    for role in READ_ROLES:
        lines.append(f"GRANT SELECT ({anchor_cols}) ON {DB}.{ANCHORS} TO '{role}';")
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS, *DROPS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((ERASURE_NAME, ERASURE_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
