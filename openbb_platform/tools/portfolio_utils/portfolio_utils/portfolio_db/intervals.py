"""In-force intervals of canonical generations (#1643, data-model 3.11).

``canonical_generation_intervals`` records, per account and resource (a
*chain*), which generation was in force over which half-open interval
``[in_force_from, in_force_to)``. It is written in the same InnoDB transaction
as every pointer move, so as-known-at reads never have to infer history from
``published_at`` / ``superseded_at`` (an earlier generation made effective
again would reopen its window and overlap later periods):

* **publish** (:mod:`.publish.snapshots`, :mod:`.publish.activities`): the
  open interval of the chain is closed at the publish instant and the new
  generation's interval opened there (``opened_by = 'publish'``);
* **owner rollback** (:mod:`.publish.pointer_rollback`, #1640): the same, for
  the earlier generation made effective again (``'rollback'``);
* **erasure** (:mod:`.erasure_mysql`, #1580): before a SnapTrade generation is
  deleted, its intervals keep their bounds but lose the generation id
  (``generation_id = NULL``: *erased*); when the erased generation was in
  force, the chain's open interval is closed at the erasure instant and the
  restored generation's interval opened there (``'erasure_restore'``).

Rows are never deleted (no DELETE grant, a trigger refuses it); a closed
interval never changes. At most one interval per chain is open (unique key on
a generated ``open_marker``). Callers hold the chain head lock (``FOR UPDATE``
on the newest generation of the chain), which serializes every writer of one
chain.
"""

# ruff: noqa: S608

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

TABLE = "canonical_generation_intervals"
OPENED_BY = ("publish", "rollback", "erasure_restore", "backfill")
INSERT_COLUMNS = (
    "owner_id",
    "account_id",
    "resource",
    "generation_id",
    "generation_no",
    "in_force_from",
    "opened_by",
)

# The chain's open interval. ``FOR UPDATE`` (the column UPDATE grant on
# ``in_force_to`` allows it); the chain head lock already serializes writers.
SQL_LOCK_OPEN = (
    f"SELECT id, generation_id, in_force_from FROM {TABLE} WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s AND in_force_to IS NULL FOR UPDATE"
)
# With no open interval (an erasure left the chain without a generation), the
# latest end: a new interval never starts before it (the INSERT trigger
# refuses that), so a clock step back is clamped here too.
SQL_LAST_END = (
    f"SELECT MAX(in_force_to) FROM {TABLE} WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s"
)
SQL_CLOSE = (
    f"UPDATE {TABLE} SET in_force_to = %s WHERE owner_id = %s AND id = %s "
    "AND in_force_to IS NULL"
)
SQL_OPEN = (
    f"INSERT INTO {TABLE} ({', '.join(INSERT_COLUMNS)}) VALUES "
    f"({', '.join(['%s'] * len(INSERT_COLUMNS))})"
)


def erase_sql(n: int) -> str:
    """Clear the generation id of the intervals of ``n`` generations (erasure)."""
    marks = ", ".join(["%s"] * n)
    return (
        f"UPDATE {TABLE} SET generation_id = NULL WHERE owner_id = %s "
        f"AND generation_id IN ({marks})"
    )


def move(  # pylint: disable=too-many-arguments
    cur: Any,
    chain: tuple[str, str, str],
    at: datetime,
    opened_by: str,
    generation: tuple[str, int] | None,
    fail: Callable[[str], BaseException],
) -> datetime:
    """Close the open interval of ``chain`` and open one for ``generation``.

    ``chain`` is ``(owner_id, account_id, resource)``; ``generation`` is
    ``(generation_id, generation_no)``, or None to close only (an erasure that
    leaves the chain without a generation). ``at`` never precedes the open
    interval's start (a clock step back would otherwise break the CHECK) nor,
    with no open interval, the chain's latest end (the INSERT trigger); the
    instant used is returned. Raises ``fail(code)`` on an inconsistent chain.
    """
    if opened_by not in OPENED_BY:
        raise fail("interval_opened_by")
    owner, account, resource = chain
    cur.execute(SQL_LOCK_OPEN, (owner, account, resource))
    rows = list(cur.fetchall())
    if len(rows) > 1:  # the unique open_marker makes this unreachable
        raise fail("interval_conflict")
    if rows:
        interval_id, _gid, start = rows[0]
        if start is not None and start > at:
            at = start
        cur.execute(SQL_CLOSE, (at, owner, interval_id))
        if cur.rowcount != 1:
            raise fail("interval_conflict")
    elif generation is not None:
        cur.execute(SQL_LAST_END, (owner, account, resource))
        last = cur.fetchone()
        if last and last[0] is not None and last[0] > at:
            at = last[0]
    if generation is not None:
        gid, gno = generation
        cur.execute(SQL_OPEN, (owner, account, resource, gid, int(gno), at, opened_by))
    return at
