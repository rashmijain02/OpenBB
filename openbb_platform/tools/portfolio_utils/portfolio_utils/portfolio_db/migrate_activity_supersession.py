"""Additive migration: activity supersession for source header corrections (#1607).

DRY RUN by default; ``--apply`` opt-in (owner, after a backup). Runs AFTER
``portfolio_erasure_lifecycle_guard`` (#1703), which runs after
``portfolio_activity_lifecycle`` (#1683).

Owner decision G2 (2026-12-18): a source correction that changes an activity's
header (class, trade date/time, settle date, instrument) **supersedes** the
activity. Headers, the ``(trade_date, id)`` keyset and ``activity_revisions``
stay immutable; no role gets UPDATE on a header column. In ONE publish
transaction the activity publisher (``publish.activities``):

1. inserts a NEW activity with the corrected header and its revision 1, linked
   under the same lineage key;
2. appends a publisher-written **retiring** revision (lifecycle ``cancelled``)
   to the OLD activity, moves its pointer there and sets its status to
   ``superseded`` (the enum value exists since FS-012a);
3. records the link in **``activity_supersessions``** (this migration):
   ``old_activity_id -> new_activity_id``, the ``retiring_revision_id`` and the
   checkpoint ``generation_id``.

Objects:

* ``activity_supersessions``: ids only (no amounts, no lineage keys). One row
  per old activity and per new activity (a chain is linear), one per retiring
  revision. Owner-scoped FKs; the activity and revision FKs are ``ON DELETE
  CASCADE`` so the #1580 erasure (which deletes SnapTrade-derived activities and
  revisions) removes the link with either side, inside the same row operation,
  with no DELETE privilege on this table (the eraser only counts the links it
  takes, for its tombstone). ``BEFORE UPDATE`` and ``BEFORE DELETE``
  refuse every direct change (cascades fire no trigger). ``BEFORE INSERT``
  accepts a row only when the old activity is ``superseded`` with the retiring
  revision as its effective revision, written by ``generation_id``; the new
  activity is ``effective`` on the same account, its effective revision is its
  revision 1 of the same generation; and old and new differ.
* ``trg_activity_revision_lifecycles_bi_v2`` replaces the #1683
  ``trg_activity_revision_lifecycles_bi`` (new first, then the old one dropped,
  so the table is never unguarded). It keeps every v1 check and admits one more
  status: a ``cancelled`` publisher row whose activity is ``superseded`` **and**
  whose revision is the ``retiring_revision_id`` of that activity's
  ``activity_supersessions`` row (so ``superseded`` can never stand in for an
  ordinary cancellation).

Grants (text only, ``--emit-grants``; privileges.md "Activity supersession
(#1607)"):

* ``pdp_publisher``: ``SELECT, INSERT`` on ``activity_supersessions`` (it
  resolves the live head of a lineage through it and writes the link). Its
  existing column UPDATE ``activities (status, effective_revision_id)`` sets
  ``superseded``; nothing new on ``activities``.
* ``pdp_reader`` (and so the #1649 verifier user, which holds it): ``SELECT``.
* ``pdp_eraser``: column ``SELECT`` on the key columns (:data:`ERASER_COLUMNS`),
  to lock and count the links the cascade removes; no DELETE.
* ``pdp_migrator`` (trigger definer): ``SELECT`` on the table and column SELECT
  on what the triggers read (:data:`MIGRATOR_GUARD_COLUMNS`; kept by the #1683
  post-backfill revokes).

No UPDATE or DELETE grant on the table, no ``GRANT OPTION``, no ``*.*``.

**Order:** phase 1 (``--emit-grants=roles``), ``--apply``, phase 2
(``--emit-grants=tables``), THEN deploy the publisher and the eraser. The
publisher's lineage lookup reads ``activity_supersessions`` on every activity
publish, plain creations included, so deployed before the migration every
activity publish fails closed (1146/1142) and nothing is written; the eraser
counts the links in every erasure, so it fails closed (rolls back) the same
way.

    python -m portfolio_utils.portfolio_db.migrate_activity_supersession       # dry run
    python -m portfolio_utils.portfolio_db.migrate_activity_supersession --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_activity_supersession --apply
    python -m portfolio_utils.portfolio_db.migrate_activity_supersession --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the trigger DDL is fixed text built from module constants only.
# ruff: noqa: T201, S608
# pylint: disable=protected-access

from __future__ import annotations

import sys

from . import migrate_activity_lifecycle as _lifecycle
from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import ID, TAIL, TS
from .migrate_erasure_lifecycle_guard import (
    MIGRATION_NAME as GUARD_NAME,
    MIGRATION_VERSION as GUARD_VERSION,
)
from .publish import activities as ap

MIGRATION_NAME = "portfolio_activity_supersession"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = ap.SUPERSESSION_TABLE
LIFECYCLES = _lifecycle.TABLE
PUBLISHER_ROLE = "pdp_publisher"
ERASER_ROLE = "pdp_eraser"
READER_ROLE = "pdp_reader"
MIGRATOR_ROLE = "pdp_migrator"
LIFECYCLE_BI_V1 = f"trg_{LIFECYCLES}_bi"  # migrate_activity_lifecycle
LIFECYCLE_BI_V2 = f"trg_{LIFECYCLES}_bi_v2"
SUPERSESSION_COLUMNS = ap.SUPERSESSION_COLUMNS
# the eraser locks and counts the links it takes (erasure_mysql, ids never kept)
ERASER_COLUMNS = ("owner_id", *SUPERSESSION_COLUMNS)
NOT_RETIRED = f"{TABLE}: the old activity is not retired by this revision"
NOT_SUCCESSOR = f"{TABLE}: the new activity is not its successor"
SAME_ACTIVITY = f"{TABLE}: an activity cannot supersede itself"
APPEND_ONLY = f"{TABLE} is committed evidence: rows are never changed"

# What the triggers read as their definer (pdp_migrator), column by column.
MIGRATOR_GUARD_COLUMNS: dict[str, tuple[str, ...]] = {
    TABLE: ("owner_id", *SUPERSESSION_COLUMNS),
    "activities": ("id", "owner_id", "account_id", "status", "effective_revision_id"),
    "activity_revisions": (
        "id",
        "owner_id",
        "activity_id",
        "revision_no",
        "generation_id",
    ),
}


def _fk(column: str, parent: str) -> str:
    return (
        f"CONSTRAINT fk_{TABLE}_{column} FOREIGN KEY (owner_id, {column}) "
        f"REFERENCES {parent} (owner_id, id) ON DELETE CASCADE"
    )


SUPERSESSIONS = Table(
    TABLE,
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    f"    owner_id {ID} NOT NULL,\n"
    f"    old_activity_id {ID} NOT NULL,\n"
    f"    new_activity_id {ID} NOT NULL,\n"
    f"    retiring_revision_id {ID} NOT NULL,\n"
    f"    generation_id {ID} NOT NULL,\n"
    f"    recorded_at {TS} NOT NULL DEFAULT CURRENT_TIMESTAMP(6),\n"
    "    PRIMARY KEY (owner_id, old_activity_id),\n"
    f"    UNIQUE KEY uq_{TABLE}_new (owner_id, new_activity_id),\n"
    f"    UNIQUE KEY uq_{TABLE}_retiring (owner_id, retiring_revision_id),\n"
    f"    INDEX idx_{TABLE}_generation (owner_id, generation_id),\n"
    f"    CONSTRAINT fk_{TABLE}_owner FOREIGN KEY (owner_id) REFERENCES owners (id),\n"
    f"    {_fk('old_activity_id', 'activities')},\n"
    f"    {_fk('new_activity_id', 'activities')},\n"
    f"    {_fk('retiring_revision_id', 'activity_revisions')},\n"
    f"    {_fk('generation_id', 'canonical_generations')}\n"
    f") {TAIL}",
)


def _supersession_insert_body() -> str:
    retired = (
        "EXISTS (SELECT 1 FROM activities o JOIN activity_revisions r "
        "ON r.owner_id = o.owner_id AND r.activity_id = o.id "
        "AND r.id = o.effective_revision_id "
        "WHERE o.owner_id = NEW.owner_id AND o.id = NEW.old_activity_id "
        "AND o.status = 'superseded' "
        "AND o.effective_revision_id = NEW.retiring_revision_id "
        "AND r.generation_id = NEW.generation_id)"
    )
    successor = (
        "EXISTS (SELECT 1 FROM activities n JOIN activities o "
        "ON o.owner_id = n.owner_id AND o.id = NEW.old_activity_id "
        "AND o.account_id = n.account_id JOIN activity_revisions r "
        "ON r.owner_id = n.owner_id AND r.activity_id = n.id "
        "AND r.id = n.effective_revision_id "
        "WHERE n.owner_id = NEW.owner_id AND n.id = NEW.new_activity_id "
        "AND n.status = 'effective' AND r.revision_no = 1 "
        "AND r.generation_id = NEW.generation_id)"
    )
    return (
        "    IF NEW.old_activity_id = NEW.new_activity_id THEN\n"
        f"        {signal(SAME_ACTIVITY)}\n"
        "    END IF;\n"
        f"    IF NOT {retired} THEN\n"
        f"        {signal(NOT_RETIRED)}\n"
        "    END IF;\n"
        f"    IF NOT {successor} THEN\n"
        f"        {signal(NOT_SUCCESSOR)}\n"
        "    END IF;"
    )


def _status_clause_v2(rev: str) -> str:
    """v1's status rule, or: cancelled + superseded by THIS retiring revision."""
    return (
        "EXISTS (SELECT 1 FROM activity_revisions r JOIN activities a "
        "ON a.id = r.activity_id AND a.owner_id = r.owner_id "
        f"WHERE r.id = {rev} AND (a.status = CASE NEW.lifecycle "
        "WHEN 'cancelled' THEN 'rejected' ELSE 'effective' END "
        "OR (NEW.lifecycle = 'cancelled' AND a.status = 'superseded' "
        f"AND EXISTS (SELECT 1 FROM {TABLE} s WHERE s.owner_id = a.owner_id "
        "AND s.old_activity_id = a.id AND s.retiring_revision_id = r.id))))"
    )


TABLES: tuple[Table, ...] = (SUPERSESSIONS,)
# created first (the v2 lifecycle guard before its v1 is dropped)
TRIGGERS: tuple[Table, ...] = (
    trigger(f"trg_{TABLE}_bi", TABLE, "INSERT", _supersession_insert_body()),
    trigger(f"trg_{TABLE}_bu", TABLE, "UPDATE", f"    {signal(APPEND_ONLY)}"),
    # cascaded deletes (erasure of either activity) fire no trigger
    trigger(f"trg_{TABLE}_bd", TABLE, "DELETE", f"    {signal(APPEND_ONLY)}"),
    trigger(
        LIFECYCLE_BI_V2,
        LIFECYCLES,
        "INSERT",
        _lifecycle._insert_body(_status_clause_v2),
    ),
)
DROPS: tuple[Table, ...] = (
    Table(f"drop {LIFECYCLE_BI_V1}", f"DROP TRIGGER IF EXISTS {LIFECYCLE_BI_V1}"),
)


def roles_sql() -> str:
    """Phase 1 text (before ``--apply``): the roles the phase 2 grants name."""
    roles = ", ".join(
        f"'{r}'" for r in (PUBLISHER_ROLE, ERASER_ROLE, READER_ROLE, MIGRATOR_ROLE)
    )
    return (
        "-- openbb_portfolio activity supersession (#1607). Text only; owner "
        "applies after review.\n"
        f"CREATE ROLE IF NOT EXISTS {roles};"
    )


def table_grants_sql() -> str:
    """Phase 2 text (after ``--apply``): publisher, reader and trigger definer."""
    lines = [
        "-- openbb_portfolio activity supersession grants (#1607). Run AFTER "
        "--apply, BEFORE deploying the publisher.",
        "-- publisher: resolves the live head of a lineage and records the link "
        "(no UPDATE, no DELETE; headers stay immutable)",
        f"GRANT SELECT, INSERT ON {DB}.{TABLE} TO '{PUBLISHER_ROLE}';",
        "-- reader (and the rebuild verifier user, which holds pdp_reader)",
        f"GRANT SELECT ON {DB}.{TABLE} TO '{READER_ROLE}';",
        "-- eraser: locks and counts the links the FK cascade removes (no DELETE)",
        f"GRANT SELECT ({', '.join(ERASER_COLUMNS)}) ON {DB}.{TABLE} "
        f"TO '{ERASER_ROLE}';",
        "-- trigger definer reads exactly these columns",
    ]
    for table, cols in MIGRATOR_GUARD_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{MIGRATOR_ROLE}';"
        )
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS, *DROPS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((GUARD_NAME, GUARD_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
