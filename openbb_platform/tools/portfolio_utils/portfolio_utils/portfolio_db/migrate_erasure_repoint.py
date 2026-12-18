"""Additive migration: erasure re-points kept revision links (#1673).

DRY RUN by default; ``--apply`` opt-in (owner, after a backup). Runs AFTER
``portfolio_erasure_hardening``.

``activity_revisions.supersedes_revision_id`` has an owner-scoped FK with no
``ON DELETE`` clause (RESTRICT). When erasure deletes a SnapTrade-only revision
of a shared activity and a kept revision supersedes it, the delete failed with
1451 and the whole erasure rolled back. Owner decision (2026-12-17): the
eraser re-points the kept revision's link to its nearest surviving predecessor
(NULL when none survives) and records the re-point; erasure always succeeds
for this case.

* **``erasure_revision_repoints``** (the erasure ledger's DB record of each
  re-point): owner, tombstone id, activity id, the kept revision, the erased
  revision it superseded (``from_revision_id``) and the new link
  (``to_revision_id``, NULL when no predecessor survives), and the time. Ids
  only, never amounts or content hashes. No FK to revisions or activities, so a
  later erasure of those rows is never blocked and the record outlives them.
  ``BEFORE UPDATE`` and ``BEFORE DELETE`` refuse every change (append-only).
  A ``BEFORE INSERT`` trigger accepts a row only when the kept revision
  currently supersedes ``from_revision_id`` (same owner and activity), the
  walk from ``from_revision_id`` up the supersedes chain reaches
  ``to_revision_id`` (or the root, for NULL) within ``MAX_DEPTH`` steps through
  SnapTrade-derived revisions only (the ones erasure may delete), and no
  revision on that walk still has an ``activity_source_links`` row (the
  eraser deletes the SnapTrade links first).
* **The re-point and the delete are one statement.** An ``AFTER INSERT``
  trigger on the ledger (definer ``pdp_migrator``) re-points the kept link
  (compare-and-set on ``from_revision_id``) and then deletes every revision
  the walk skipped, ``from_revision_id`` first. The INSERT is the only way to
  re-point, and it fails as a whole when any of that fails, so a link is
  never moved off a revision that survives (#1673 security follow-up: a
  ledger row with a made-up tombstone id re-pointed a link while the
  skipped revision stayed). MySQL has no deferred checks, so "the skipped
  revision is deleted in the same transaction" cannot be checked at commit;
  doing both in one statement makes it hold by construction. ``pdp_eraser``
  has no UPDATE on ``activity_revisions`` at all.
* **Immutability, narrowed by one exception.** ``trg_activity_revisions_bu``
  (``migrate_facts``) refused every UPDATE. It is replaced by
  ``trg_activity_revisions_bu_v2`` (created first, then the old one dropped, so
  the table is never unguarded), which still refuses every UPDATE except one
  that changes ``supersedes_revision_id`` alone (every other column compared
  NULL-safe) to exactly the target of a matching ``erasure_revision_repoints``
  row. A ledger row exists only after its INSERT (and so its re-point and
  delete) succeeded, after which no link equals its ``from_revision_id`` any
  more; so the only UPDATE that passes is the one the ledger trigger makes,
  for every account, the administrator included.

``content_sha256`` does not cover ``supersedes_revision_id`` (it is the
revision's own content, see ``publish.activities``), so a re-pointed revision
keeps its hash and the #1649 rebuild verifier (which never reads the link)
still answers ``match``.

Grants (text only, ``--emit-grants``; privileges.md "Erasure re-point (#1673)"):

* ``pdp_eraser``: column ``SELECT (supersedes_revision_id, revision_no)`` on
  ``activity_revisions`` (keys only, never amounts); ``INSERT`` on
  ``erasure_revision_repoints``. No UPDATE, no DELETE on the ledger.
* ``pdp_migrator`` (trigger definer): column SELECT on every
  ``activity_revisions`` column (the v2 trigger compares OLD and NEW of each),
  and on the re-point columns the triggers read; column ``UPDATE
  (supersedes_revision_id)`` and ``DELETE`` on ``activity_revisions`` for the
  ledger's ``AFTER INSERT`` trigger (the ``activity_revisions`` delete guard
  still applies to it). The migrator account is not locked: the owner runs
  ``--apply`` as it and uses it for nothing else (owner-operated, #1703); it
  may be locked between applies (``ACCOUNT LOCK``), triggers still run as
  their definer.

No ``GRANT OPTION``, no ``*.*``, no schema-wide grant.

**Order:** phase 1 (``--emit-grants=roles``), ``--apply``, phase 2
(``--emit-grants=tables``), then deploy the eraser code that reads the links.
That code reads ``supersedes_revision_id`` for every erasure that touches an
activity revision, so deployed before phase 2 it fails closed (1143): the
erasure rolls back (``incomplete``) and ``erasure_ledger --reapply --apply``
finishes it afterwards. Old code after ``--apply`` behaves as before.

    python -m portfolio_utils.portfolio_db.migrate_erasure_repoint       # dry run
    python -m portfolio_utils.portfolio_db.migrate_erasure_repoint --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_erasure_repoint --apply
    python -m portfolio_utils.portfolio_db.migrate_erasure_repoint --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the trigger DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import ID, TS
from .migrate_erasure import DB, ROLE, _snap_generation
from .migrate_erasure_hardening import (
    MIGRATION_NAME as HARDENING_NAME,
    MIGRATION_VERSION as HARDENING_VERSION,
)
from .migrate_facts import UUID_PK, _table

MIGRATION_NAME = "portfolio_erasure_repoint"
MIGRATION_VERSION = "1"
REPOINTS = "erasure_revision_repoints"
REVISIONS = "activity_revisions"
LINKS = "activity_source_links"
LINK = "supersedes_revision_id"
OLD_TRIGGER = f"trg_{REVISIONS}_bu"  # migrate_facts.immutable_trigger
NEW_TRIGGER = f"trg_{REVISIONS}_bu_v2"
# Supersedes chain walk bound. The recursive CTE runs at most MAX_DEPTH + 1
# recursion iterations (the last finds no row), which must stay within
# cte_max_recursion_depth (default 1000); past the bound the walk stops short
# of its target and the trigger SIGNALs instead of failing with 3636.
MAX_DEPTH = 999

# Every activity_revisions column (migrate_facts), in table order. The v2
# trigger compares each but the link OLD/NEW; a unit test pins it to the DDL.
REVISION_COLUMNS: tuple[str, ...] = (
    "id",
    "owner_id",
    "activity_id",
    "revision_no",
    "valid_as_of",
    "observed_at",
    "original_type",
    *(
        c
        for name in (
            "units",
            "price",
            "amount",
            "fee",
            "commission",
            "accrued_interest",
            "fx_rate",
        )
        for c in (name, f"{name}_state")
    ),
    "currency",
    "description",
    "content_sha256",
    LINK,
    "generation_id",
    "created_at",
)
REPOINT_COLUMNS = (
    "owner_id",
    "activity_id",
    "revision_id",
    "from_revision_id",
    "to_revision_id",
)
# what pdp_eraser may read and change on activity_revisions (keys only)
ERASER_REVISION_SELECT = (LINK, "revision_no")
# what the ledger trigger's definer changes (pdp_eraser has no UPDATE)
MIGRATOR_REVISION_UPDATE = (LINK,)
UPDATE_REFUSED = f"{REVISIONS} is committed evidence: rows are never updated"
REPOINT_FAILED = (
    f"{REPOINTS}: the re-point or the delete of the skipped revisions failed"
)


def _build_tables() -> tuple[Table, ...]:
    return (
        _table(
            REPOINTS,
            UUID_PK,
            [
                f"tombstone_id {ID} NOT NULL",
                f"activity_id {ID} NOT NULL",
                f"revision_id {ID} NOT NULL",
                f"from_revision_id {ID} NOT NULL",
                f"to_revision_id {ID} NULL",
                f"repointed_at {TS} NOT NULL",
            ],
            [
                f"UNIQUE KEY uq_{REPOINTS}_link (owner_id, revision_id, "
                "from_revision_id)",
                f"INDEX idx_{REPOINTS}_tombstone (owner_id, tombstone_id)",
            ],
        ),
    )


def _skipped_path() -> str:
    """Recursive CTE: revisions the re-point skips (``from`` up to ``to``).

    Starts at ``NEW.from_revision_id`` and follows ``supersedes_revision_id``
    until the next link is ``NEW.to_revision_id`` (or NULL). Each row also
    carries that next link, so the caller can check the walk reached ``to``.
    """
    return (
        "WITH RECURSIVE p (id, nxt, depth) AS ("
        f"SELECT q.id, q.{LINK}, 0 FROM {REVISIONS} q "
        "WHERE q.id = NEW.from_revision_id AND q.owner_id = NEW.owner_id "
        f"UNION ALL SELECT q.id, q.{LINK}, p.depth + 1 FROM p "
        f"JOIN {REVISIONS} q ON q.id = p.nxt AND q.owner_id = NEW.owner_id "
        f"WHERE NOT (p.nxt <=> NEW.to_revision_id) AND p.depth < {MAX_DEPTH})"
    )


def _insert_body() -> str:
    msg = (
        f"{REPOINTS}: only a link to an erasable revision can be re-pointed to "
        "its nearest earlier revision"
    )
    kept = (
        f"EXISTS (SELECT 1 FROM {REVISIONS} v WHERE v.id = NEW.revision_id "
        "AND v.owner_id = NEW.owner_id AND v.activity_id = NEW.activity_id "
        f"AND v.{LINK} = NEW.from_revision_id)"
    )
    reached = (
        f"EXISTS ({_skipped_path()} SELECT 1 FROM p "
        "WHERE p.nxt <=> NEW.to_revision_id)"
    )
    unsafe = (
        f"EXISTS ({_skipped_path()} SELECT 1 FROM p JOIN {REVISIONS} q "
        f"ON q.id = p.id WHERE NOT {_snap_generation('q.generation_id')})"
    )
    linked = (  # the eraser deletes the skipped revisions' source links first
        f"EXISTS ({_skipped_path()} SELECT 1 FROM p JOIN {LINKS} l "
        "ON l.revision_id = p.id AND l.owner_id = NEW.owner_id)"
    )
    return (
        f"    IF NOT ({kept}) OR NOT ({reached}) OR {unsafe} OR {linked} THEN\n"
        f"        {signal(msg)}\n"
        "    END IF;"
    )


def _apply_body() -> str:
    """``AFTER INSERT`` on the ledger: re-point, then delete what was skipped.

    One statement with the INSERT, so a link is never moved off a revision
    that survives. The walk was bounded and checked by the ``BEFORE INSERT``
    trigger; the counter here only keeps the loop finite regardless.
    """
    fail = signal(REPOINT_FAILED)
    return (
        f"    DECLARE cur {ID} DEFAULT NULL;\n"
        f"    DECLARE nxt {ID} DEFAULT NULL;\n"
        "    DECLARE n INT DEFAULT 0;\n"
        f"    UPDATE {REVISIONS} SET {LINK} = NEW.to_revision_id "
        "WHERE owner_id = NEW.owner_id AND id = NEW.revision_id "
        f"AND {LINK} = NEW.from_revision_id;\n"
        f"    IF ROW_COUNT() <> 1 THEN\n        {fail}\n    END IF;\n"
        "    SET cur = NEW.from_revision_id;\n"
        "    WHILE cur IS NOT NULL AND NOT (cur <=> NEW.to_revision_id) DO\n"
        f"        IF n > {MAX_DEPTH} THEN\n            {fail}\n        END IF;\n"
        "        SET nxt = NULL;\n"
        f"        SELECT {LINK} INTO nxt FROM {REVISIONS} "
        "WHERE owner_id = NEW.owner_id AND id = cur;\n"
        f"        DELETE FROM {REVISIONS} WHERE owner_id = NEW.owner_id AND id = cur;\n"
        f"        IF ROW_COUNT() <> 1 THEN\n            {fail}\n        END IF;\n"
        "        SET cur = nxt;\n"
        "        SET n = n + 1;\n"
        "    END WHILE;"
    )


def _update_body() -> str:
    same = " AND ".join(f"OLD.{c} <=> NEW.{c}" for c in REVISION_COLUMNS if c != LINK)
    recorded = (
        f"EXISTS (SELECT 1 FROM {REPOINTS} x WHERE x.owner_id = OLD.owner_id "
        f"AND x.revision_id = OLD.id AND x.from_revision_id = OLD.{LINK} "
        f"AND x.to_revision_id <=> NEW.{LINK})"
    )
    return (
        f"    IF NOT ({same}) OR OLD.{LINK} <=> NEW.{LINK} OR NOT {recorded} THEN\n"
        f"        {signal(UPDATE_REFUSED)}\n"
        "    END IF;"
    )


def _build_triggers() -> tuple[Table, ...]:
    append_only = f"{REPOINTS} is append-only: re-points are never changed or removed"
    return (
        trigger(f"trg_{REPOINTS}_bi", REPOINTS, "INSERT", _insert_body()),
        trigger(f"trg_{REPOINTS}_ai", REPOINTS, "INSERT", _apply_body(), "AFTER"),
        trigger(f"trg_{REPOINTS}_bu", REPOINTS, "UPDATE", f"    {signal(append_only)}"),
        trigger(f"trg_{REPOINTS}_bd", REPOINTS, "DELETE", f"    {signal(append_only)}"),
        # v2 first, then the old one dropped: never an unguarded moment
        trigger(NEW_TRIGGER, REVISIONS, "UPDATE", _update_body()),
        Table(f"drop {OLD_TRIGGER}", f"DROP TRIGGER IF EXISTS {OLD_TRIGGER}"),
    )


TABLES = _build_tables()
TRIGGERS = _build_triggers()

# What the triggers read as their definer (pdp_migrator), column by column.
MIGRATOR_GUARD_COLUMNS: dict[str, tuple[str, ...]] = {
    REVISIONS: REVISION_COLUMNS,
    REPOINTS: REPOINT_COLUMNS,
    LINKS: ("owner_id", "revision_id"),
    "canonical_generations": ("id", "receipt_id", "snapshot_id"),
    "ingest_receipts": ("id", "source_kind"),
    "account_snapshots": ("id", "source_kind"),
}


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the roles exist from ``portfolio_erasure``."""
    return (
        "-- openbb_portfolio erasure re-point (#1673). Text only; owner applies "
        "after review.\n"
        f"CREATE ROLE IF NOT EXISTS '{ROLE}', 'pdp_migrator';"
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): the eraser's link grants, column by column."""
    lines = [
        "-- openbb_portfolio erasure re-point per-table grants (#1673). Run AFTER "
        "--apply.",
        f"GRANT SELECT ({', '.join(ERASER_REVISION_SELECT)}) ON {DB}.{REVISIONS} "
        f"TO '{ROLE}';",
        f"GRANT INSERT ON {DB}.{REPOINTS} TO '{ROLE}';",
        "-- the ledger's AFTER INSERT trigger re-points and deletes as its definer",
        f"GRANT UPDATE ({', '.join(MIGRATOR_REVISION_UPDATE)}), DELETE ON "
        f"{DB}.{REVISIONS} TO 'pdp_migrator';",
        "-- trigger definer reads exactly these columns",
    ]
    for table, cols in MIGRATOR_GUARD_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO 'pdp_migrator';"
        )
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((HARDENING_NAME, HARDENING_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
