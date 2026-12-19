"""Additive migration: activity revision lifecycle (#1683, #1653 design I1).

Adds ``activity_revision_lifecycles``, an insert-only side table (owner's
choice Q5, option B) that records whether each published activity revision is
``active`` or ``cancelled``. ``activity_revisions`` keeps no lifecycle column
(the lifecycle is only inside ``content_sha256``) and ``activities.status``
only reflects the current effective revision, so without this table an
as-known-at read could not exclude an activity that was cancelled at the cut
and reinstated later (#1653 design 4.1, D4).

* **Columns**: ``revision_id`` (PK, owner-scoped FK to ``activity_revisions``),
  ``owner_id``, ``lifecycle`` (``active``/``cancelled``), ``recorded_by``
  (``publisher``/``backfill``), ``recorded_at``. No amounts, no labels.
* **Insert-only**: a ``BEFORE UPDATE`` trigger refuses every update (the
  ``migrate_facts`` immutability trigger, same name pattern); ``activity_revisions``
  and its own immutability trigger are not touched.
* **``BEFORE INSERT``** (every row): the revision must be published (non-NULL
  ``generation_id``, a generation of resource ``activities``). A ``publisher``
  row must also match what the publisher already wrote in the same
  transaction: ``cancelled`` needs ``supersedes_revision_id``; (1) the revision's
  generation is its chain's newest by number (true under number reuse: the new
  generation is the head); (2) the revision is its activity's
  ``effective_revision_id`` (so the row is written after the pointer
  compare-and-set); (3) ``cancelled`` iff ``activities.status = 'rejected'``,
  ``active`` iff ``'effective'`` (``publish/activities.py``, ``SQL_SET_EFFECTIVE``).
  A ``backfill`` row needs the gate below. So a role holding INSERT cannot
  record a lifecycle for an older revision or one that contradicts the status;
  only the gated, hash-verified backfill records older revisions.
* **Erasure**: ``BEFORE DELETE`` accepts a row only while its revision is
  SnapTrade-derived (the ``portfolio_erasure`` revision guard); the eraser
  deletes the rows of the revisions it deletes, before them. Superseded by
  #1704 (``migrate_erasure_lifecycle_guard``): the revision FK cascades and
  every direct delete is refused.
* **Backfill gate** (same pattern as #1643): ``activity_lifecycle_backfill_sessions``
  (only ``pdp_migrator`` may insert; the backfill opens ``CONNECTION_ID()`` at
  the start of each account's transaction and closes it before the commit, so
  an open session is never visible to another connection; a ``BEFORE UPDATE``
  trigger lets a session close once) and the one-row
  ``activity_lifecycle_backfill_closed`` flag the owner sets with
  ``--emit-revokes`` (UPDATE and DELETE refused). A ``backfill`` row needs an
  open session of the *calling* connection and no closed flag.

**Backfill** (:func:`backfill`, hash-verified): for every published revision
without a row it recomputes ``content_sha256`` from the stored columns for each
pinned publisher version (:data:`PINNED_PUBLISHER_VERSIONS`) and each
lifecycle, and records the lifecycle iff every match names one lifecycle. No
match, or matches for both, is ``lifecycle_unprovable``: the revision stays
unrecorded (a read that picks it answers ``history_unavailable``) and the CLI
reports the count (never values) and exits 1. Legacy revisions
(``generation_id`` NULL) are never recorded (never known). Dry run by default.

**Grants** (text only; privileges.md "Activity revision lifecycle (#1653)"):
``pdp_publisher`` INSERT; ``pdp_eraser`` column SELECT ``(owner_id,
revision_id)`` and DELETE; ``pdp_reader`` SELECT and column SELECT
``erasure_tombstones (owner_id, erased_at)`` (the read API's pre-#1643 erasure
flag; never ``erased_counts``); ``pdp_migrator`` SELECT on the three tables and
column SELECTs its triggers read as definer, plus, until the required
``--emit-revokes``, INSERT on the side table, INSERT and column UPDATE
``(closed_at)`` on the sessions and column SELECTs on the hashed columns (those
of ``activity_revisions`` stay: #1673's update trigger reads them all). No
DELETE except the eraser's, no table UPDATE, no ``*.*``, no GRANT OPTION. No
writer role gets any grant on the gate tables.

Apply order (owner; after a backup; requires ``portfolio_generation_intervals``)::

    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle              # dry run
    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle --apply
    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle --emit-grants=tables
    # deploy the publisher and the eraser together; stop every old writer
    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle --backfill   # counts only
    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle --backfill --apply
    python -m portfolio_utils.portfolio_db.migrate_activity_lifecycle --emit-revokes

Until phase 2 the new publisher and eraser fail closed (1142/1146: no activity
publish or erasure commits). The backfill covers every published revision
without a row, so revisions an old publisher wrote between ``--apply`` and the
deploy are covered too.
"""

# CLI: prints are its output (DDL, names and counts only, never credentials
# or values).
# ruff: noqa: T201,S608

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Any

from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from ._migrate import (
    Migration,
    MissingSettings,
    Table,
    _db_error_types,
    _describe,
    default_connect,
    resolve_target,
    run_migration,
    signal,
    trigger,
)
from .migrate_core import ID, TAIL, TS
from .migrate_erasure import (
    MIGRATOR_GUARD_COLUMNS as _erasure_guards,
    _snap_revision,
)
from .migrate_erasure_hardening import MIGRATOR_GUARD_COLUMNS as _hardening_guards
from .migrate_erasure_repoint import MIGRATOR_GUARD_COLUMNS as _repoint_guards
from .migrate_facts import ROWID, immutable_trigger
from .migrate_generation_intervals import (
    MIGRATION_NAME as INTERVALS_NAME,
    MIGRATION_VERSION as INTERVALS_VERSION,
    TRIGGER_COLUMNS as _interval_trigger_columns,
)
from .publish import activities as ap

MIGRATION_NAME = "portfolio_activity_lifecycle"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = ap.LIFECYCLE_TABLE
CLOSED_TABLE = "activity_lifecycle_backfill_closed"
SESSIONS_TABLE = "activity_lifecycle_backfill_sessions"
TABLE_NAMES = (TABLE, CLOSED_TABLE, SESSIONS_TABLE)
PUBLISHER_ROLE = "pdp_publisher"
ERASER_ROLE = "pdp_eraser"
READER_ROLE = "pdp_reader"
MIGRATOR_ROLE = "pdp_migrator"
LIFECYCLES = ap.LIFECYCLES
RECORDED_BY = (ap.RECORDED_BY_PUBLISHER, "backfill")
# Every PUBLISHER_VERSION ``publish/activities.py`` has ever written. A test
# fails when the current constant is missing; append, never remove.
PINNED_PUBLISHER_VERSIONS = ("portfolio-db-activity-publisher/1",)
# Columns the triggers read as their definer (kept after the revoke).
TRIGGER_COLUMNS: dict[str, tuple[str, ...]] = {
    "activity_revisions": (
        "id",
        "owner_id",
        "activity_id",
        "generation_id",
        "supersedes_revision_id",
    ),
    "activities": ("id", "owner_id", "effective_revision_id", "status"),
    "canonical_generations": (
        "id",
        "owner_id",
        "account_id",
        "resource",
        "generation_no",
    ),
}
# The stored inputs of ``content_sha256`` (backfill only, revoked afterwards
# except what a trigger still reads: since #1673 every revision column).
HEADER_COLUMNS = (
    "activity_class",
    "trade_date",
    "trade_at",
    "time_precision",
    "settle_date",
    "instrument_id",
)
AMOUNT_COLUMNS = tuple(
    c for name in ap.REVISION_AMOUNTS for c in (name, f"{name}_state")
)
BACKFILL_COLUMNS: dict[str, tuple[str, ...]] = {
    "activity_revisions": (
        "id",
        "owner_id",
        "activity_id",
        "revision_no",
        "valid_as_of",
        "original_type",
        *AMOUNT_COLUMNS,
        "currency",
        "description",
        "content_sha256",
        "supersedes_revision_id",
        "generation_id",
    ),
    "activities": ("id", "owner_id", "account_id", *HEADER_COLUMNS),
    "canonical_generations": (
        "id",
        "owner_id",
        "account_id",
        "resource",
        "generation_no",
    ),
}
ERASER_COLUMNS = ("owner_id", "revision_id")
READER_TOMBSTONE_COLUMNS = ("owner_id", "erased_at")


def _published(rev: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM activity_revisions r JOIN canonical_generations g "
        "ON g.id = r.generation_id AND g.owner_id = r.owner_id "
        f"WHERE r.id = {rev} AND r.owner_id = NEW.owner_id "
        "AND g.resource = 'activities')"
    )


def _status_clause(rev: str) -> str:
    """v1: a publisher row's lifecycle matches ``activities.status``."""
    return (
        "EXISTS (SELECT 1 FROM activity_revisions r JOIN activities a "
        "ON a.id = r.activity_id AND a.owner_id = r.owner_id "
        f"WHERE r.id = {rev} AND a.status = CASE NEW.lifecycle "
        "WHEN 'cancelled' THEN 'rejected' ELSE 'effective' END)"
    )


def _insert_body(status_clause: Callable[[str], str] = _status_clause) -> str:
    """Return the ``BEFORE INSERT`` body (#1607 v2 passes its status clause)."""
    rev = "NEW.revision_id"
    not_head = (
        "EXISTS (SELECT 1 FROM activity_revisions r JOIN canonical_generations g "
        "ON g.id = r.generation_id AND g.owner_id = r.owner_id "
        "JOIN canonical_generations h ON h.owner_id = g.owner_id "
        "AND h.account_id = g.account_id AND h.resource = g.resource "
        f"AND h.generation_no > g.generation_no WHERE r.id = {rev})"
    )
    effective = (
        "EXISTS (SELECT 1 FROM activity_revisions r JOIN activities a "
        "ON a.id = r.activity_id AND a.owner_id = r.owner_id "
        f"WHERE r.id = {rev} AND a.effective_revision_id = {rev})"
    )
    status = status_clause(rev)
    no_predecessor = (
        f"EXISTS (SELECT 1 FROM activity_revisions r WHERE r.id = {rev} "
        "AND r.supersedes_revision_id IS NULL)"
    )
    return (
        f"    IF NOT {_published(rev)} THEN\n"
        f"        {signal(f'{TABLE}: only a published activity revision')}\n"
        "    END IF;\n"
        f"    IF NEW.recorded_by = '{ap.RECORDED_BY_PUBLISHER}' THEN\n"
        f"        IF NEW.lifecycle = 'cancelled' AND {no_predecessor} THEN\n"
        f"            {signal(f'{TABLE}: a cancellation needs a predecessor')}\n"
        "        END IF;\n"
        f"        IF {not_head} THEN\n"
        f"            {signal(f'{TABLE}: publisher row not of the chain head')}\n"
        "        END IF;\n"
        f"        IF NOT {effective} THEN\n"
        f"            {signal(f'{TABLE}: publisher row not the effective revision')}\n"
        "        END IF;\n"
        f"        IF NOT {status} THEN\n"
        f"            {signal(f'{TABLE}: publisher row contradicts the status')}\n"
        "        END IF;\n"
        "    ELSE\n"
        f"        IF EXISTS (SELECT 1 FROM {CLOSED_TABLE}) THEN\n"
        f"            {signal(f'{TABLE}: the backfill is closed')}\n"
        "        END IF;\n"
        # CONNECTION_ID() is the session's, not the definer's; only a session
        # holding INSERT on the sessions table (the migrator) opens one
        f"        IF NOT EXISTS (SELECT 1 FROM {SESSIONS_TABLE} "
        "WHERE connection_id = CONNECTION_ID() AND closed_at IS NULL) THEN\n"
        f"            {signal(f'{TABLE}: a backfill row needs a migrator session')}\n"
        "        END IF;\n"
        "    END IF;"
    )


def _build() -> tuple[Table, ...]:
    lifecycles = ", ".join(f"'{v}'" for v in LIFECYCLES)
    recorded = ", ".join(f"'{v}'" for v in RECORDED_BY)
    side = Table(
        TABLE,
        f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
        f"    revision_id {ID} NOT NULL PRIMARY KEY,\n"
        f"    owner_id {ID} NOT NULL,\n"
        f"    lifecycle ENUM({lifecycles}) NOT NULL,\n"
        f"    recorded_by ENUM({recorded}) NOT NULL,\n"
        f"    recorded_at {TS} NOT NULL DEFAULT CURRENT_TIMESTAMP(6),\n"
        f"    CONSTRAINT fk_{TABLE}_owner FOREIGN KEY (owner_id) "
        "REFERENCES owners (id),\n"
        f"    CONSTRAINT fk_{TABLE}_revision_id FOREIGN KEY (owner_id, revision_id) "
        "REFERENCES activity_revisions (owner_id, id)\n"
        f") {TAIL}",
    )
    closed = Table(
        CLOSED_TABLE,
        f"CREATE TABLE IF NOT EXISTS {CLOSED_TABLE} (\n"
        "    id TINYINT UNSIGNED NOT NULL PRIMARY KEY,\n"
        f"    closed_at {TS} NOT NULL DEFAULT CURRENT_TIMESTAMP(6),\n"
        f"    CONSTRAINT ck_{CLOSED_TABLE}_single CHECK (id = 1)\n"
        f") {TAIL}",
    )
    sessions = Table(
        SESSIONS_TABLE,
        f"CREATE TABLE IF NOT EXISTS {SESSIONS_TABLE} (\n"
        f"    id {ROWID},\n"
        "    connection_id BIGINT UNSIGNED NOT NULL,\n"
        f"    opened_at {TS} NOT NULL DEFAULT CURRENT_TIMESTAMP(6),\n"
        f"    closed_at {TS} NULL,\n"
        f"    INDEX idx_{SESSIONS_TABLE}_conn (connection_id, closed_at)\n"
        f") {TAIL}",
    )
    session_fixed = " AND ".join(
        f"NEW.{c} <=> OLD.{c}" for c in ("id", "connection_id", "opened_at")
    )
    return (
        side,
        closed,
        sessions,
        trigger(f"trg_{TABLE}_bi", TABLE, "INSERT", _insert_body()),
        immutable_trigger(TABLE),
        trigger(
            f"trg_{TABLE}_erase_bd",
            TABLE,
            "DELETE",
            f"    IF NOT {_snap_revision('OLD.revision_id')} THEN\n"
            f"        {signal(f'{TABLE}: only SnapTrade-derived rows can be erased')}"
            "\n    END IF;",
        ),
        *(
            trigger(
                f"trg_{CLOSED_TABLE}_b{ev[0].lower()}",
                CLOSED_TABLE,
                ev,
                f"    {signal(f'{CLOSED_TABLE}: the backfill stays closed')}",
            )
            for ev in ("UPDATE", "DELETE")
        ),
        trigger(
            f"trg_{SESSIONS_TABLE}_bu",
            SESSIONS_TABLE,
            "UPDATE",
            f"    IF NOT ({session_fixed}) OR OLD.closed_at IS NOT NULL "
            "OR NEW.closed_at IS NULL THEN\n"
            f"        {signal(f'{SESSIONS_TABLE}: a session only closes, once')}\n"
            "    END IF;",
        ),
    )


TABLES = _build()


def roles_sql() -> str:
    """Phase 1 text: the roles the phase 2 grants name (all pre-existing)."""
    roles = ", ".join(
        f"'{r}'" for r in (PUBLISHER_ROLE, ERASER_ROLE, READER_ROLE, MIGRATOR_ROLE)
    )
    return (
        "-- openbb_portfolio activity revision lifecycle (#1683). Text only; "
        "owner applies.\n"
        f"CREATE ROLE IF NOT EXISTS {roles};"
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``: who may record, read and erase lifecycles."""
    lines = [
        "-- openbb_portfolio activity revision lifecycle grants (#1683). Run AFTER "
        "--apply.",
        "-- publisher: one row per new revision, after the pointer compare-and-set",
        f"GRANT INSERT ON {DB}.{TABLE} TO '{PUBLISHER_ROLE}';",
        "-- erasure: the rows of the revisions it deletes (delete guard: "
        "SnapTrade-derived only)",
        f"GRANT SELECT ({', '.join(ERASER_COLUMNS)}), DELETE ON {DB}.{TABLE} "
        f"TO '{ERASER_ROLE}';",
        "-- the read API's as-known-at reads: lifecycles and the pre-#1643 erasure "
        "flag (times only, never erased_counts)",
        f"GRANT SELECT ON {DB}.{TABLE} TO '{READER_ROLE}';",
        f"GRANT SELECT ({', '.join(READER_TOMBSTONE_COLUMNS)}) ON "
        f"{DB}.erasure_tombstones TO '{READER_ROLE}';",
        "-- migrator: trigger definer (reads NEW/OLD and the gate) and the "
        "one-off backfill",
        f"GRANT SELECT, INSERT ON {DB}.{TABLE} TO '{MIGRATOR_ROLE}';",
    ]
    for table, cols in BACKFILL_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{MIGRATOR_ROLE}';"
        )
    lines.append("-- the INSERT trigger's checks (kept after the post-backfill revoke)")
    for table, cols in TRIGGER_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{MIGRATOR_ROLE}';"
        )
    lines += [
        "-- backfill gate: the INSERT trigger reads both tables as definer; only "
        "the migrator opens and closes a backfill session (no writer role gets "
        "any grant on them; the owner sets the closed flag)",
        f"GRANT SELECT ON {DB}.{CLOSED_TABLE} TO '{MIGRATOR_ROLE}';",
        f"GRANT SELECT, INSERT ON {DB}.{SESSIONS_TABLE} TO '{MIGRATOR_ROLE}';",
        f"GRANT UPDATE (closed_at) ON {DB}.{SESSIONS_TABLE} TO '{MIGRATOR_ROLE}';",
    ]
    return "\n".join(lines)


def kept_migrator_columns() -> dict[str, set[str]]:
    """Columns a trigger (this or another migration's) reads as definer."""
    # #1703/#1704 runs after this migration and imports it (lazy: no cycle)
    from . import (  # pylint: disable=import-outside-toplevel
        migrate_activity_supersession as _supersession,
        migrate_erasure_lifecycle_guard as _guard,
    )

    keep: dict[str, set[str]] = {}
    for guards in (
        _erasure_guards,
        _hardening_guards,
        _repoint_guards,  # #1673 trg_activity_revisions_bu_v2
        _interval_trigger_columns,
        TRIGGER_COLUMNS,
        _guard.MIGRATOR_GUARD_COLUMNS,
        _supersession.MIGRATOR_GUARD_COLUMNS,  # #1607 supersession + v2 guard
    ):
        for table, cols in guards.items():
            keep.setdefault(table, set()).update(cols)
    return keep


def post_backfill_revokes_sql() -> str:
    """Owner text, required once ``--backfill --apply`` has run (#1683).

    Sets the closed flag first (every later ``backfill`` row is refused,
    whoever writes it), then revokes the migrator's INSERT on the side table,
    its INSERT and UPDATE on the sessions and the backfill-only column
    SELECTs, keeping every column a trigger reads as its definer.
    """
    keep = kept_migrator_columns()
    lines = [
        "-- openbb_portfolio activity revision lifecycle: after --backfill --apply "
        "(#1683). Text only; owner applies.",
        "-- 1. close the backfill for good (re-running this text is a no-op)",
        f"INSERT IGNORE INTO {DB}.{CLOSED_TABLE} (id) VALUES (1);",
        "-- 2. the migrator can no longer record lifecycles or open a session",
        "--    (IF EXISTS: re-running the whole text is a no-op)",
        f"REVOKE IF EXISTS INSERT ON {DB}.{TABLE} FROM '{MIGRATOR_ROLE}';",
        f"REVOKE IF EXISTS INSERT ON {DB}.{SESSIONS_TABLE} FROM '{MIGRATOR_ROLE}';",
        f"REVOKE IF EXISTS UPDATE (closed_at) ON {DB}.{SESSIONS_TABLE} "
        f"FROM '{MIGRATOR_ROLE}';",
    ]
    for table, cols in BACKFILL_COLUMNS.items():
        only = [c for c in cols if c not in keep.get(table, set())]
        if only:
            lines.append(
                f"REVOKE IF EXISTS SELECT ({', '.join(only)}) ON {DB}.{table} "
                f"FROM '{MIGRATOR_ROLE}';"
            )
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((INTERVALS_NAME, INTERVALS_VERSION),),
)


# ---- backfill -------------------------------------------------------------------

UNPROVABLE = "lifecycle_unprovable"
_UNRECORDED_FROM = (
    "FROM activity_revisions r JOIN activities a ON a.id = r.activity_id "
    f"AND a.owner_id = r.owner_id LEFT JOIN {TABLE} l ON l.revision_id = r.id "
    "WHERE r.generation_id IS NOT NULL AND l.revision_id IS NULL"
)
SQL_ACCOUNTS = (
    f"SELECT DISTINCT a.owner_id, a.account_id {_UNRECORDED_FROM} "
    "ORDER BY a.owner_id, a.account_id"
)
# FOR SHARE: a publisher of this account (FOR UPDATE on its chain head) waits
# until the account's backfill commits, and vice versa.
SQL_LOCK_CHAIN = (
    "SELECT id FROM canonical_generations WHERE owner_id = %s AND account_id = %s "
    "AND resource = 'activities' ORDER BY generation_no FOR SHARE"
)
REVISION_READ = (
    "r.id",
    "r.content_sha256",
    "r.supersedes_revision_id",
    *(f"a.{c}" for c in HEADER_COLUMNS),
    "r.valid_as_of",
    "r.original_type",
    *(f"r.{c}" for c in AMOUNT_COLUMNS),
    "r.currency",
    "r.description",
)
SQL_UNRECORDED = (
    f"SELECT {', '.join(REVISION_READ)} {_UNRECORDED_FROM} "
    "AND a.owner_id = %s AND a.account_id = %s ORDER BY r.activity_id, r.revision_no"
)
SQL_SESSION_OPEN = (
    f"INSERT INTO {SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())"
)
SQL_SESSION_CLOSE = (
    f"UPDATE {SESSIONS_TABLE} SET closed_at = UTC_TIMESTAMP(6) "
    "WHERE connection_id = CONNECTION_ID() AND closed_at IS NULL"
)
SQL_INSERT_BACKFILL = (
    f"INSERT INTO {TABLE} (revision_id, owner_id, lifecycle, recorded_by) "
    "VALUES (%s, %s, %s, 'backfill')"
)


def prove_lifecycle(row: Sequence[Any]) -> str | None:
    """Return the one lifecycle the stored hash proves, else ``None``.

    ``row`` is one :data:`SQL_UNRECORDED` row (:data:`REVISION_READ` order).
    Every pinned version and lifecycle is tried; a lifecycle is proven only
    when all matches name it. A ``cancelled`` revision may have no
    predecessor any more (#1673: an erasure re-points a kept revision's
    ``supersedes_revision_id`` to NULL when none survives); the hash still
    proves it, so neither the backfill nor the trigger requires one for a
    ``backfill`` row. A stored zero is also tried as
    ``-0``: the publisher hashes ``Decimal('-0')`` as ``"-0"`` but MySQL stores
    and returns ``0`` (found by A17), and the lifecycle is a separate hash
    field, so the sign of a zero never decides which lifecycle matches.
    """
    sha = row[1]
    i = 3
    header = tuple(row[i : i + len(HEADER_COLUMNS)])
    i += len(HEADER_COLUMNS)
    valid_as_of, original_type = row[i], row[i + 1]
    i += 2
    stored: list[Amount] = []
    for _name in ap.REVISION_AMOUNTS:
        stored.append(Amount(FieldState(row[i + 1]), row[i]))
        i += 2
    currency, description = row[i], row[i + 1]
    found = {
        lifecycle
        for version in PINNED_PUBLISHER_VERSIONS
        for amounts in ap.signed_zero_variants(stored)
        for lifecycle in LIFECYCLES
        if ap.revision_content_sha256(
            version=version,
            header=header,
            valid_as_of=valid_as_of,
            original_type=original_type,
            amounts=amounts,
            currency=currency,
            description=description,
            lifecycle=lifecycle,
        )
        == sha
    }
    if len(found) != 1:
        return None
    return found.pop()


def backfill(conn: Any, apply: bool) -> dict[str, int]:
    """Prove (and with ``apply`` record) every unrecorded lifecycle; return counts."""
    cur = conn.cursor()
    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    cur.execute(SQL_ACCOUNTS)
    accounts = list(cur.fetchall())
    conn.rollback()
    counts = {
        "accounts": len(accounts),
        "revisions": 0,
        "active": 0,
        "cancelled": 0,
        UNPROVABLE: 0,
    }
    for owner, account in accounts:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.begin()
        try:
            cur.execute(SQL_LOCK_CHAIN, (owner, account))
            cur.fetchall()
            cur.execute(SQL_UNRECORDED, (owner, account))
            proven: list[tuple[str, str]] = []
            for row in cur.fetchall():
                counts["revisions"] += 1
                lifecycle = prove_lifecycle(row)
                if lifecycle is None:
                    counts[UNPROVABLE] += 1
                else:
                    counts[lifecycle] += 1
                    proven.append((row[0], lifecycle))
            if apply and proven:
                # this transaction's session; closed before the commit, so an
                # open one is never visible to another connection
                cur.execute(SQL_SESSION_OPEN)
                for revision_id, lifecycle in proven:
                    cur.execute(SQL_INSERT_BACKFILL, (revision_id, owner, lifecycle))
                cur.execute(SQL_SESSION_CLOSE)
        except BaseException:
            conn.rollback()
            raise
        if apply:
            conn.commit()
        else:
            conn.rollback()
    return counts


def _run_backfill(
    argv: list[str],
    connect: Callable[..., Any],
    out: Callable[[str], Any],
) -> int:
    parser = argparse.ArgumentParser(description="backfill (dry run by default)")
    parser.add_argument("--backfill", action="store_true", required=True)
    parser.add_argument("--database", default=MIGRATION.database)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    try:
        target = resolve_target(args.database, allowed=MIGRATION.database)
    except ValueError as exc:
        out(str(exc))
        return 2
    if args.apply and not args.yes:
        typed = input(f"type the database name to backfill {target}: ")
        if typed.strip() != target:
            out("aborted: database name did not match")
            return 2
    try:
        conn = connect(target)
    except (MissingSettings, *_db_error_types()) as exc:
        out(str(exc) if isinstance(exc, MissingSettings) else _describe(exc))
        return 1
    try:
        autocommit = getattr(conn, "autocommit", None)
        if callable(autocommit):
            autocommit(False)
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        if not row or row[0] != target:
            out("aborted: connected database does not match the target")
            return 2
        counts = backfill(conn, apply=args.apply)
    except _db_error_types() as exc:
        out(_describe(exc))
        return 1
    finally:
        conn.close()
    summary = ", ".join(f"{k}={v}" for k, v in counts.items())
    out(
        f"backfill {'applied' if args.apply else 'dry run (nothing written)'}: {summary}"
    )
    if counts[UNPROVABLE]:
        out(
            f"{UNPROVABLE}: {counts[UNPROVABLE]} revision(s) stay unrecorded; a read "
            "that picks one answers history_unavailable"
        )
        return 1
    return 0


def run(
    argv: list[str] | None = None,
    connect: Callable[..., Any] = default_connect,
    out: Callable[[str], Any] = print,
) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args == ["--emit-revokes"]:
        out(post_backfill_revokes_sql())
        return 0
    if "--backfill" in args:
        return _run_backfill(args, connect, out)
    return run_migration(MIGRATION, args, connect=connect, out=out)


if __name__ == "__main__":
    sys.exit(run())
