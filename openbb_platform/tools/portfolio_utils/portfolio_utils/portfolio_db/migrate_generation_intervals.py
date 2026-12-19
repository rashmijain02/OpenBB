"""Additive migration: in-force intervals of canonical generations (#1643).

Adds ``canonical_generation_intervals`` (see :mod:`.intervals`) and a
deterministic backfill from the rows that already exist.

Why a table (data-model 3.11, "History"): a generation made effective again
(owner rollback #1640, erasure restore #1580) used to get ``superseded_at =
NULL``, which reopened its ``[published_at, superseded_at)`` window over
periods when other generations were in force; an as-of read that picked the
highest generation number in that window could return the wrong one. The
interval table records each period in force explicitly, written in the same
transaction as the pointer move, and the read API's as-of query reads it.

* **Columns**: owner, account, resource, ``generation_id`` (NULL once that
  generation was erased), ``generation_no`` (NULL only for an erased period
  the backfill could not number), ``in_force_from``, ``in_force_to`` (NULL
  while open), ``opened_by`` (``publish``, ``rollback``, ``erasure_restore``,
  ``backfill``). No amounts, no labels.
* **Invariants**: at most one open interval per chain (``UNIQUE`` on a stored
  generated ``open_marker``); ``in_force_to >= in_force_from`` (CHECK);
  owner-scoped FKs to the account and the generation. ``BEFORE INSERT``: a
  non-NULL ``generation_id`` must name a generation of the row's own chain
  (same owner, account, resource) with the row's ``generation_no`` (the FK
  checks the owner only); a writer (``opened_by <> 'backfill'``) only opens an
  open interval starting no earlier than the chain's latest bound
  (``MAX(COALESCE(in_force_to, in_force_from))``); a ``backfill`` row is
  refused once the backfill is closed, needs an open migrator backfill session
  (below), and must end no later than the chain's earliest ``in_force_from``
  (anything goes on an empty chain), so the backfill can never write over
  history the code already recorded. ``BEFORE UPDATE``
  refuses everything except closing an open interval once and clearing
  ``generation_id`` of a SnapTrade-derived generation (erasure; the
  generation must still exist at that moment, so it runs before the delete,
  which the FK enforces). ``BEFORE DELETE`` refuses every delete.
* **Who may write a backfill row** (#1643 review). Two small bookkeeping
  tables, no amounts and no ids of facts:

  - ``generation_interval_backfill_closed``: one row (``id = 1``, ``CHECK``)
    that the owner inserts in the required post-backfill step
    (``--emit-revokes``); its triggers refuse UPDATE and DELETE, so once set
    every later ``backfill`` row is refused, whoever writes it and whatever
    grants are re-applied. No role is granted any write on it.
  - ``generation_interval_backfill_sessions``: the backfill inserts
    ``CONNECTION_ID()`` at the start of each chain's transaction and closes it
    (``closed_at``) before the commit, so an open session is never visible to
    another connection. The INSERT trigger requires an open session of the
    *calling* connection for a ``backfill`` row. Only ``pdp_migrator`` holds
    INSERT on it (and loses it in the post-backfill revoke); a ``BEFORE
    UPDATE`` trigger lets a session close once and never reopen.

  Why not ``USER()``/``CURRENT_USER()``: the trigger runs as its definer, so
  ``CURRENT_USER()`` (and the active roles) are the definer's, and ``USER()``
  is a deployment-specific login the DDL cannot know. ``CONNECTION_ID()`` is
  always the calling session's, and the session row ties the right to write
  ``backfill`` to a grant the writer roles never hold.
* **Least privilege** (phase 2): ``pdp_publisher`` and ``pdp_pointer_rollback``
  SELECT, INSERT and column UPDATE ``(in_force_to)``; ``pdp_eraser`` SELECT,
  INSERT and column UPDATE ``(in_force_to, generation_id)``; ``pdp_reader``
  SELECT; ``pdp_migrator`` SELECT (its triggers read the table and
  ``OLD``/``NEW`` as definer), column SELECT ``canonical_generations (id,
  owner_id, account_id, resource, generation_no)`` (the chain check), SELECT on
  both backfill gate tables, INSERT and column UPDATE ``(closed_at)`` on the
  sessions, and INSERT plus column SELECTs on the source rows for the
  backfill. No writer role gets any grant on the gate tables. No DELETE, no
  table UPDATE, no LOCK TABLES, no GRANT OPTION, no ``*.*``. After the
  backfill the owner **must** apply the ``--emit-revokes`` text
  (:func:`post_backfill_revokes_sql`): it sets the closed flag, then revokes
  the migrator's INSERT on the intervals, its INSERT and UPDATE on the
  sessions and the backfill-only column SELECTs.

Apply order (owner; ``PDP_PORTFOLIO_DB_*`` set for the migrator; after a
backup; requires ``portfolio_pointer_rollback``, whose decision rows the
backfill reads). The order is binding::

    python -m portfolio_utils.portfolio_db.migrate_generation_intervals              # dry run
    python -m portfolio_utils.portfolio_db.migrate_generation_intervals --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_generation_intervals --apply
    python -m portfolio_utils.portfolio_db.migrate_generation_intervals --emit-grants=tables
    # deploy the code that writes and reads the intervals; stop every old writer
    python -m portfolio_utils.portfolio_db.migrate_generation_intervals --backfill   # counts only
    python -m portfolio_utils.portfolio_db.migrate_generation_intervals --backfill --apply
    python -m portfolio_utils.portfolio_db.migrate_generation_intervals --emit-revokes

The backfill runs **after** the new code is deployed and immediately after it.
Never the other way round: code that does not write intervals, moving a
pointer after the backfill, would leave the chain's last backfilled interval
open over periods when another generation was in force, and the new code would
close it late; closed intervals are immutable, so that history could never be
corrected. With this order the new code writes every move from the deploy on
and the backfill only fills each chain's history *before* its first existing
interval (:func:`plan_chain` cuts there; the ``BEFORE INSERT`` trigger refuses
anything else). Between phase 2 and the deploy the old code keeps working (it
ignores the table); until phase 2 is applied the new code fails closed
(1142/1146: no publish, rollback or erasure commits). Until the backfill, as-of
reads before a chain's first interval answer ``miss``.

**Backfill rule** (per chain, deterministic; :func:`plan_chain`): events are
every surviving generation's publish (``published_at``) and every rollback
decision (``decided_at`` -> ``to_generation_id``), ordered by time, then
publish before rollback, then generation number. Each event opens an interval
that the next event closes. Where a generation's recorded ``superseded_at``
falls strictly inside its interval, it was superseded by a generation erased
since: the interval ends there and an *erased* interval (no generation, no
number) runs to the next event. If the last interval's generation is not the
chain's effective one (an erasure restored an earlier generation), the last
interval is closed at the owner's first erasure at or after its start (or at
its start when none is recorded) and the effective generation is in force from
there. Periods of generations erased before this migration whose bounds were
erased with them cannot be recovered: they are attributed to the generation
that was in force before (exactly what the old window query returned).

Zero-length intervals (#1683, #1653 design 3.5): two events at the same
instant give the earlier one an interval with ``end == start``. Snapshot chains
drop it (an as-of pick never lands on it). ``activities`` chains keep it: a
generation is known to an as-known-at read from its first interval's start, so
a surviving activities generation without any interval would make every later
cut of its chain ``history_unavailable``; ``[t, t)`` reads like the
same-microsecond close and open the writers produce.

Known approximations (old rows do not hold more): erasure tombstones are
owner-wide (``erasure_tombstones`` has no account or chain), so a restore is
dated at the owner's first erasure at or after the last interval's start, which
may be another binding's erasure, and the tombstone's ``erased_at``, not the
instant the erasure transaction committed. A restore followed by a later
publish or rollback leaves no trace in the rows (the restored generation's
``superseded_at`` is overwritten), so that restored period is reported as
erased up to the next event.
"""

# CLI: prints are its output (DDL, names and counts only, never credentials
# or values).
# ruff: noqa: T201,S608

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from . import intervals as iv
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
    _snap_generation,
)
from .migrate_erasure_hardening import MIGRATOR_GUARD_COLUMNS as _hardening_guards
from .migrate_facts import ROWID, _fk, _table
from .migrate_pointer_rollback import (
    MIGRATION_NAME as ROLLBACK_NAME,
    MIGRATION_VERSION as ROLLBACK_VERSION,
    TABLE as DECISIONS,
)

MIGRATION_NAME = "portfolio_generation_intervals"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
TABLE = iv.TABLE
WRITER_ROLES = ("pdp_publisher", "pdp_pointer_rollback")
ERASER_ROLE = "pdp_eraser"
READER_ROLE = "pdp_reader"
MIGRATOR_ROLE = "pdp_migrator"
# The backfill gate (#1643 review): a one-row "closed" flag the owner sets in
# the required post-backfill step, and the migrator's per-transaction session
# rows (see the module docstring, "Who may write a backfill row").
CLOSED_TABLE = "generation_interval_backfill_closed"
SESSIONS_TABLE = "generation_interval_backfill_sessions"
TABLE_NAMES = (TABLE, CLOSED_TABLE, SESSIONS_TABLE)
# Chains whose zero-length backfill intervals are kept (#1683, see the docstring).
KEEP_EMPTY_RESOURCES = ("activities",)
# Columns the INSERT trigger reads as its definer: the generation must be the
# row's own chain (owner, account, resource) and number.
TRIGGER_COLUMNS: dict[str, tuple[str, ...]] = {
    "canonical_generations": (
        "id",
        "owner_id",
        "account_id",
        "resource",
        "generation_no",
    ),
}
# Columns the backfill reads (ids, numbers and instants; never an amount).
BACKFILL_COLUMNS: dict[str, tuple[str, ...]] = {
    "canonical_generations": (
        "id",
        "owner_id",
        "account_id",
        "resource",
        "generation_no",
        "published_at",
        "superseded_at",
        "effective_marker",
    ),
    DECISIONS: (
        "owner_id",
        "account_id",
        "resource",
        "to_generation_id",
        "to_generation_no",
        "decided_at",
    ),
    "erasure_tombstones": ("owner_id", "erased_at"),
}


def _build() -> tuple[Table, ...]:
    opened = ", ".join(f"'{o}'" for o in iv.OPENED_BY)
    table = _table(
        TABLE,
        ROWID,
        [
            f"account_id {ID} NOT NULL",
            "resource VARCHAR(32) NOT NULL",
            f"generation_id {ID} NULL",
            "generation_no BIGINT UNSIGNED NULL",
            f"in_force_from {TS} NOT NULL",
            f"in_force_to {TS} NULL",
            f"opened_by ENUM({opened}) NOT NULL",
            "open_marker TINYINT AS (CASE WHEN in_force_to IS NULL THEN 1 END) "
            "STORED",
        ],
        [
            f"UNIQUE KEY uq_{TABLE}_open (owner_id, account_id, resource, "
            "open_marker)",
            f"INDEX idx_{TABLE}_from (owner_id, account_id, resource, "
            "in_force_from)",
            f"CONSTRAINT ck_{TABLE}_bounds CHECK "
            "(in_force_to IS NULL OR in_force_to >= in_force_from)",
            _fk(TABLE, "account_id", "accounts"),
            _fk(TABLE, "generation_id", "canonical_generations"),
        ],
    )
    fixed = " AND ".join(
        f"NEW.{c} <=> OLD.{c}"
        for c in (
            "id",
            "owner_id",
            "account_id",
            "resource",
            "generation_no",
            "in_force_from",
            "opened_by",
            "created_at",
        )
    )
    update_body = (
        f"    IF NOT ({fixed}) THEN\n"
        f"        {signal(f'{TABLE}: only in_force_to and generation_id change')}\n"
        "    END IF;\n"
        "    IF OLD.in_force_to IS NOT NULL "
        "AND NOT (NEW.in_force_to <=> OLD.in_force_to) THEN\n"
        f"        {signal(f'{TABLE}: a closed interval is final')}\n"
        "    END IF;\n"
        "    IF NOT (NEW.generation_id <=> OLD.generation_id) AND "
        f"(NEW.generation_id IS NOT NULL OR NOT "
        f"{_snap_generation('OLD.generation_id')}) THEN\n"
        f"        {signal(f'{TABLE}: only an erased SnapTrade generation is cleared')}\n"
        "    END IF;"
    )
    chain = (
        f"FROM {TABLE} WHERE owner_id = NEW.owner_id "
        "AND account_id = NEW.account_id AND resource = NEW.resource"
    )
    insert_body = (
        f"    DECLARE last_bound {TS} DEFAULT NULL;\n"
        f"    DECLARE first_from {TS} DEFAULT NULL;\n"
        # the FK checks the owner only: the generation must be this chain's
        "    IF NEW.generation_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
        "canonical_generations g WHERE g.id = NEW.generation_id "
        "AND g.owner_id = NEW.owner_id AND g.account_id = NEW.account_id "
        "AND g.resource = NEW.resource "
        "AND g.generation_no = NEW.generation_no) THEN\n"
        f"        {signal(f'{TABLE}: the generation is not this chain')}\n"
        "    END IF;\n"
        "    IF NEW.opened_by <> 'backfill' THEN\n"
        "        IF NEW.in_force_to IS NOT NULL THEN\n"
        f"            {signal(f'{TABLE}: a writer opens an open interval')}\n"
        "        END IF;\n"
        "        SELECT MAX(COALESCE(in_force_to, in_force_from)) INTO last_bound "
        f"{chain};\n"
        "        IF last_bound IS NOT NULL AND NEW.in_force_from < last_bound THEN\n"
        f"            {signal(f'{TABLE}: an interval never starts in the past')}\n"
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
        f"        SELECT MIN(in_force_from) INTO first_from {chain};\n"
        "        IF first_from IS NOT NULL AND (NEW.in_force_to IS NULL "
        "OR NEW.in_force_to > first_from) THEN\n"
        f"            {signal(f'{TABLE}: a backfill only writes before the history')}\n"
        "        END IF;\n"
        "    END IF;"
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
        table,
        closed,
        sessions,
        trigger(f"trg_{TABLE}_bi", TABLE, "INSERT", insert_body),
        trigger(f"trg_{TABLE}_bu", TABLE, "UPDATE", update_body),
        trigger(
            f"trg_{TABLE}_bd",
            TABLE,
            "DELETE",
            f"    {signal(f'{TABLE} is append-only: intervals are never removed')}",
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
        f"'{r}'" for r in (*WRITER_ROLES, ERASER_ROLE, READER_ROLE, MIGRATOR_ROLE)
    )
    return (
        "-- openbb_portfolio generation in-force intervals (#1643). Text only; "
        "owner applies.\n"
        f"CREATE ROLE IF NOT EXISTS {roles};"
    )


def table_grants_sql() -> str:
    """Phase 2 text, after ``--apply``: who may read, open and close intervals."""
    lines = [
        "-- openbb_portfolio generation in-force interval grants (#1643). Run AFTER "
        "--apply.",
        "-- writers: open (INSERT) and close (in_force_to); FOR UPDATE needs the "
        "column UPDATE",
    ]
    for role in WRITER_ROLES:
        lines += [
            f"GRANT SELECT, INSERT ON {DB}.{TABLE} TO '{role}';",
            f"GRANT UPDATE (in_force_to) ON {DB}.{TABLE} TO '{role}';",
        ]
    lines += [
        "-- erasure: also clears generation_id before deleting a SnapTrade "
        "generation",
        f"GRANT SELECT, INSERT ON {DB}.{TABLE} TO '{ERASER_ROLE}';",
        f"GRANT UPDATE (in_force_to, generation_id) ON {DB}.{TABLE} "
        f"TO '{ERASER_ROLE}';",
        "-- the read API's as-of reads",
        f"GRANT SELECT ON {DB}.{TABLE} TO '{READER_ROLE}';",
        "-- migrator: trigger definer (reads OLD/NEW) and the one-off backfill",
        f"GRANT SELECT, INSERT ON {DB}.{TABLE} TO '{MIGRATOR_ROLE}';",
    ]
    for table, cols in BACKFILL_COLUMNS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{MIGRATOR_ROLE}';"
        )
    lines.append(
        "-- the INSERT trigger checks the generation is the row's chain (kept "
        "after the post-backfill revoke)"
    )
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


def post_backfill_revokes_sql() -> str:
    """Owner text, required once ``--backfill --apply`` has run (#1643).

    First sets the one-row backfill closed flag (the INSERT trigger refuses
    every ``backfill`` row from then on, whoever writes it; the flag's own
    triggers refuse its UPDATE and DELETE). Then revokes the migrator's INSERT
    on the interval table, its INSERT and UPDATE on the backfill sessions, and
    the column SELECTs only the backfill used. Keeps SELECT on the interval,
    flag and sessions tables (the INSERT trigger reads them as its definer),
    the generation columns that trigger reads (``TRIGGER_COLUMNS``) and every
    column another migration's triggers read as definer
    (``MIGRATOR_GUARD_COLUMNS`` of ``migrate_erasure`` and
    ``migrate_erasure_hardening``).
    """
    keep: dict[str, set[str]] = {}
    for guards in (_erasure_guards, _hardening_guards, TRIGGER_COLUMNS):
        for table, cols in guards.items():
            keep.setdefault(table, set()).update(cols)
    lines = [
        "-- openbb_portfolio generation intervals: after --backfill --apply "
        "(#1643). Text only; owner applies.",
        "-- 1. close the backfill for good (re-running this text is a no-op)",
        f"INSERT IGNORE INTO {DB}.{CLOSED_TABLE} (id) VALUES (1);",
        "-- 2. the migrator can no longer write intervals or open a session",
        f"REVOKE INSERT ON {DB}.{TABLE} FROM '{MIGRATOR_ROLE}';",
        f"REVOKE INSERT ON {DB}.{SESSIONS_TABLE} FROM '{MIGRATOR_ROLE}';",
        f"REVOKE UPDATE (closed_at) ON {DB}.{SESSIONS_TABLE} FROM '{MIGRATOR_ROLE}';",
    ]
    for table, cols in BACKFILL_COLUMNS.items():
        only = [c for c in cols if c not in keep.get(table, set())]
        if only:
            lines.append(
                f"REVOKE SELECT ({', '.join(only)}) ON {DB}.{table} "
                f"FROM '{MIGRATOR_ROLE}';"
            )
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=TABLES,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((ROLLBACK_NAME, ROLLBACK_VERSION),),
)


# ---- backfill -------------------------------------------------------------------


@dataclass(frozen=True)
class GenRow:
    """One surviving generation of a chain (ids, numbers, instants)."""

    id: str
    generation_no: int
    published_at: datetime
    superseded_at: datetime | None
    effective: bool


@dataclass(frozen=True)
class Planned:
    """One interval the backfill writes (``generation_id`` None: erased)."""

    generation_id: str | None
    generation_no: int | None
    start: datetime
    end: datetime | None


def plan_chain(
    gens: Sequence[GenRow],
    rollbacks: Sequence[tuple[str, int, datetime]],
    erasures: Sequence[datetime],
    first_existing: datetime | None = None,
    keep_empty: bool = False,
) -> list[Planned]:
    """Return the intervals of one chain (see the module docstring's rule).

    ``rollbacks`` are ``(to_generation_id, to_generation_no, decided_at)``;
    ``erasures`` the owner's tombstone instants. Intervals at or after
    ``first_existing`` (the chain's earliest interval already written) are
    dropped and the last kept one ends there, so a re-run writes nothing.
    ``keep_empty`` keeps intervals with ``end == start`` (``activities``
    chains, #1683); otherwise only ``end > start`` survive.
    """
    by_id = {g.id: g for g in gens}
    events = sorted(
        [(g.published_at, 0, g.generation_no, g.id) for g in gens]
        + [(at, 1, int(no), gid) for gid, no, at in rollbacks],
        key=lambda e: (e[0], e[1], e[2]),
    )
    out: list[Planned] = []
    for i, (at, _kind, no, gid) in enumerate(events):
        end = events[i + 1][0] if i + 1 < len(events) else None
        g = by_id.get(gid)
        sup = g.superseded_at if g is not None else None
        if (
            g is not None
            and sup is not None
            and sup > at
            and (end is None or sup < end)
        ):
            out += [Planned(gid, no, at, sup), Planned(None, None, sup, end)]
        else:
            out.append(Planned(gid if g is not None else None, no, at, end))
    eff = [g for g in gens if g.effective]
    if out and out[-1].end is None:
        last = out[-1]
        eff_id = eff[0].id if eff else None
        if last.generation_id is None or last.generation_id != eff_id:
            restored = min((e for e in erasures if e >= last.start), default=None)
            if eff:
                at = restored or last.start
                out[-1] = replace(last, end=at)
                out.append(Planned(eff[0].id, eff[0].generation_no, at, None))
            elif restored is not None:
                out[-1] = replace(last, end=restored)
    out = [
        p
        for p in out
        if p.end is None or p.end > p.start or (keep_empty and p.end == p.start)
    ]
    if first_existing is not None:
        out = [
            (
                replace(p, end=first_existing)
                if p.end is None or p.end > first_existing
                else p
            )
            for p in out
            if p.start < first_existing
        ]
    return out


SQL_CHAINS = (
    "SELECT DISTINCT owner_id, account_id, resource FROM canonical_generations "
    "ORDER BY owner_id, account_id, resource"
)
# FOR SHARE: a publisher, rollback or erasure of this chain (FOR UPDATE on its
# head) waits until the chain's backfill commits, and vice versa.
SQL_CHAIN_GENERATIONS = (
    "SELECT id, generation_no, published_at, superseded_at, effective_marker "
    "FROM canonical_generations WHERE owner_id = %s AND account_id = %s "
    "AND resource = %s ORDER BY generation_no FOR SHARE"
)
SQL_CHAIN_ROLLBACKS = (
    f"SELECT to_generation_id, to_generation_no, decided_at FROM {DECISIONS} "
    "WHERE owner_id = %s AND account_id = %s AND resource = %s"
)
SQL_OWNER_ERASURES = "SELECT erased_at FROM erasure_tombstones WHERE owner_id = %s"
SQL_SESSION_OPEN = (
    f"INSERT INTO {SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())"
)
SQL_SESSION_CLOSE = (
    f"UPDATE {SESSIONS_TABLE} SET closed_at = UTC_TIMESTAMP(6) "
    "WHERE connection_id = CONNECTION_ID() AND closed_at IS NULL"
)
SQL_FIRST_EXISTING = (
    f"SELECT MIN(in_force_from) FROM {TABLE} WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s FOR SHARE"
)


def backfill(conn: Any, apply: bool) -> dict[str, int]:
    """Plan (and with ``apply`` write) every chain's intervals; return counts."""
    cur = conn.cursor()
    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    cur.execute(SQL_CHAINS)
    chains = list(cur.fetchall())
    conn.rollback()
    counts = {"chains": len(chains), "intervals": 0, "erased": 0, "skipped": 0}
    for owner, account, resource in chains:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.begin()
        try:
            cur.execute(SQL_CHAIN_GENERATIONS, (owner, account, resource))
            gens = [
                GenRow(r[0], int(r[1]), r[2], r[3], r[4] == 1) for r in cur.fetchall()
            ]
            cur.execute(SQL_CHAIN_ROLLBACKS, (owner, account, resource))
            rollbacks = [(r[0], int(r[1]), r[2]) for r in cur.fetchall()]
            cur.execute(SQL_OWNER_ERASURES, (owner,))
            erasures = [r[0] for r in cur.fetchall()]
            cur.execute(SQL_FIRST_EXISTING, (owner, account, resource))
            row = cur.fetchone()
            first = row[0] if row else None
            plan = plan_chain(
                gens,
                rollbacks,
                erasures,
                first,
                keep_empty=resource in KEEP_EMPTY_RESOURCES,
            )
            if not plan:
                counts["skipped"] += 1
            elif apply:
                # open this transaction's backfill session; closed before the
                # commit, so an open one is never visible to another session
                cur.execute(SQL_SESSION_OPEN)
            # newest first: the BEFORE INSERT trigger lets a backfill row end
            # no later than the chain's earliest interval, so each row is
            # written before the one that follows it in time
            for p in reversed(plan):
                counts["intervals"] += 1
                counts["erased"] += p.generation_id is None
                if apply:
                    cur.execute(
                        "INSERT INTO canonical_generation_intervals (owner_id, "
                        "account_id, resource, generation_id, generation_no, "
                        "in_force_from, in_force_to, opened_by) VALUES "
                        "(%s, %s, %s, %s, %s, %s, %s, 'backfill')",
                        (
                            owner,
                            account,
                            resource,
                            p.generation_id,
                            p.generation_no,
                            p.start,
                            p.end,
                        ),
                    )
            if apply and plan:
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
