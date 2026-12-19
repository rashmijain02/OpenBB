"""#1658: erasure restores the generation in force before the erased one.

Offline unit tests of the predecessor walk over ``canonical_generation_intervals``
and of :meth:`MySqlErasureStore._restore_effective` on a scripted cursor. The
live MySQL scenario (owner rollback, then a SnapTrade generation erased) is in
``test_generation_intervals_live.py``. All data is synthetic.
"""

# ruff: noqa: D103, S101
# pylint: disable=missing-function-docstring,protected-access

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from portfolio_utils.portfolio_db import (
    erasure_mysql as em,
    intervals as iv,
)

D = datetime(2026, 12, 1)


def at(day: int) -> datetime:
    return D + timedelta(days=day)


def row(rid, gid, start, end, by="publish"):
    """One interval row: (id, generation_id, in_force_from, in_force_to, by)."""
    return (rid, gid, at(start), None if end is None else at(end), by)


# ---- the pure walk -------------------------------------------------------------


def test_rollback_then_erased_successor_restores_the_rolled_back_to_generation():
    # g1, g2, owner rollback g2 -> g1, SnapTrade g3 (erased: id cleared)
    rows = [
        row(1, "g1", 0, 1),
        row(2, "g2", 1, 2),
        row(3, "g1", 2, 3),  # the rollback interval
        row(4, None, 3, None),  # g3, erased, still open
    ]
    assert em.predecessor_in_force(rows) == "g1"  # never g2 (the newest left)


def test_erased_predecessors_are_walked_to_the_nearest_survivor():
    # g1 CSV, g2 CSV, rollback to g1, then two SnapTrade generations, both erased
    rows = [
        row(1, "g1", 0, 1),
        row(2, "g2", 1, 2),
        row(3, "g1", 2, 3),
        row(4, None, 3, 4),
        row(5, None, 4, None),
    ]
    assert em.predecessor_in_force(rows) == "g1"


def test_plain_chain_restores_the_previous_generation():
    rows = [row(1, "g1", 0, 1), row(2, "g2", 1, 2), row(3, None, 2, None)]
    assert em.predecessor_in_force(rows) == "g2"


@pytest.mark.parametrize(
    "rows",
    [
        [],  # no intervals (pre-#1643 chain, backfill not applied)
        [row(1, None, 0, None)],  # the erased generation was the first
        [row(1, None, 0, 1), row(2, None, 1, None)],  # every predecessor erased
        [row(1, "g1", 0, 1), row(2, None, 3, None)],  # a gap: no exact predecessor
        [row(1, "g1", 0, None)],  # the open interval survives: nothing to restore
        [row(1, "g1", 0, 1)],  # no open interval at all
    ],
)
def test_no_surviving_predecessor_falls_back(rows):
    assert em.predecessor_in_force(rows) is None


def test_zero_length_intervals_follow_insert_order():
    # rollback and publish at the same instant: [t2, t2) then [t2, open)
    rows = [
        row(1, "g1", 0, 1),
        row(2, "g2", 1, 2),
        row(3, "g1", 2, 2),  # zero-length, inserted before the erased one
        row(4, None, 2, None),
    ]
    assert em.predecessor_in_force(rows) == "g1"


def test_a_later_starting_interval_is_never_a_predecessor():
    # a zero-length writer row at the open one's start, inserted after it,
    # came after it in time: it cannot precede it
    rows = [row(4, None, 1, None), row(5, "g9", 1, 1)]
    assert em.predecessor_in_force(rows) is None


def test_backfill_inserted_after_live_intervals_still_chains():
    # #1775: the backfill ran after the chain went live, so its rows have the
    # higher ids; time order (the triggers' contract) still finds them
    rows = [
        row(1, "g2", 1, 2),  # live publish
        row(2, None, 2, None),  # g3, erased, still open
        row(3, "g0", -1, 0, "backfill"),
        row(4, "g1", 0, 1, "backfill"),
    ]
    assert em.predecessor_in_force(rows) == "g2"
    rows[0] = row(1, None, 1, 2)  # g2 erased too: walk on into the backfill
    assert em.predecessor_in_force(rows) == "g1"


def test_a_zero_length_backfill_row_precedes_a_writer_at_the_same_instant():
    # backfill [t1, t1) inserted after the live [t1, t2): still before it
    rows = [
        row(1, None, 1, 2),
        row(2, None, 2, None),
        row(3, "g0", 0, 1, "backfill"),
        row(4, "g1", 1, 1, "backfill"),
    ]
    assert em.predecessor_in_force(rows) == "g1"


# ---- _restore_effective on a scripted cursor ----------------------------------


class _Cur:
    """Answers the eraser's restore statements from a scripted chain."""

    def __init__(self, intervals, generations):
        self.intervals = intervals
        self.generations = generations  # id -> generation_no (surviving)
        self.log: list[tuple[str, tuple]] = []
        self.rowcount = 0
        self._rows: list[tuple] = []

    def execute(self, sql, params=()):
        params = tuple(params or ())
        self.log.append((sql, params))
        self.rowcount = 1
        if "effective_marker = 1" in sql and sql.startswith("SELECT"):
            self._rows = []  # the erased generation was effective
        elif sql == em.SQL_CHAIN_INTERVALS:
            self._rows = list(self.intervals)
        elif sql == em.SQL_RESTORE_CANDIDATE:
            gid = params[-1]
            no = self.generations.get(gid)
            self._rows = [] if no is None else [(gid, no)]
        elif "ORDER BY generation_no DESC LIMIT 1 FOR UPDATE" in sql:
            best = max(self.generations.items(), key=lambda kv: kv[1], default=None)
            self._rows = [] if best is None else [best]
        elif sql == iv.SQL_LOCK_OPEN:
            open_rows = [r for r in self.intervals if r[3] is None]
            self._rows = [(r[0], r[1], r[2]) for r in open_rows]
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


def _restored(cur: _Cur) -> tuple[str | None, tuple | None]:
    upd = [p for s, p in cur.log if s.startswith("UPDATE canonical_generations")]
    opened = [p for s, p in cur.log if s == iv.SQL_OPEN]
    return (upd[0][1] if upd else None), (opened[0] if opened else None)


ROLLED_BACK = [
    row(1, "g1", 0, 1),
    row(2, "g2", 1, 2),
    row(3, "g1", 2, 3),
    row(4, None, 3, None),
]


def test_restore_makes_the_predecessor_effective_and_opens_its_interval():
    cur = _Cur(ROLLED_BACK, {"g1": 1, "g2": 2})
    em.MySqlErasureStore._restore_effective(cur, "o", {("a", "positions")}, at(5))
    gid, opened = _restored(cur)
    assert gid == "g1"
    assert opened == ("o", "a", "positions", "g1", 1, at(5), "erasure_restore")
    # the candidate is locked in its own chain, owner-scoped
    (cand,) = [p for s, p in cur.log if s == em.SQL_RESTORE_CANDIDATE]
    assert cand == ("o", "a", "positions", "g1")
    assert em.SQL_RESTORE_CANDIDATE.endswith("FOR UPDATE")


def test_restore_falls_back_to_the_newest_remaining_without_a_predecessor():
    cur = _Cur([row(1, None, 0, None)], {"g1": 1, "g2": 2})
    em.MySqlErasureStore._restore_effective(cur, "o", {("a", "positions")}, at(5))
    assert _restored(cur)[0] == "g2"


def test_restore_falls_back_when_the_predecessor_is_gone():
    # the interval names g1 but the generation row is not there (fail safe)
    cur = _Cur(ROLLED_BACK, {"g2": 2})
    em.MySqlErasureStore._restore_effective(cur, "o", {("a", "positions")}, at(5))
    assert _restored(cur)[0] == "g2"


def test_restore_with_nothing_left_only_closes_the_chain():
    cur = _Cur([row(1, None, 0, None)], {})
    em.MySqlErasureStore._restore_effective(cur, "o", {("a", "positions")}, at(5))
    assert _restored(cur) == (None, None)
    assert any(s == iv.SQL_CLOSE for s, _p in cur.log)


def test_interval_read_is_owner_and_chain_scoped_ids_only():
    sql = em.SQL_CHAIN_INTERVALS
    assert "owner_id = %s AND account_id = %s AND resource = %s" in sql
    cols = sql.split("SELECT ", 1)[1].split(" FROM", 1)[0]
    assert cols == "id, generation_id, in_force_from, in_force_to, opened_by"


# ---- canary: an erased generation is never restored ----------------------------


def test_canary_erased_generation_is_never_the_restore_target():
    # whatever the chain, the target is a non-erased interval's generation id
    erased = "ERASED-CANARY-7f3a"
    rows = [
        row(1, "g1", 0, 1),
        row(2, None, 1, 2),  # an erased period (its id is already cleared)
        row(3, None, 2, None),
    ]
    got = em.predecessor_in_force(rows)
    assert got == "g1" and got != erased
    cur = _Cur(rows, {"g1": 1})
    em.MySqlErasureStore._restore_effective(cur, "o", {("a", "positions")}, at(5))
    assert all(erased not in repr(p) for _s, p in cur.log)
