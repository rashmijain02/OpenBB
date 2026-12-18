"""Opt-in live test: activity as-known-at reads on MySQL 8.4 (#1684, #1653 I2).

The section 9 worked example of ``specs/gh-1653-activity-asof/design.md`` is
built with the **real** activities publisher (CSV and SnapTrade batches) and
the **real** eraser, then read through the SQL repository as a user holding
only ``pdp_reader``. Every cut of the hand-written expectation table in
``test_read_api_as_known_at_1684`` (``TABLE``) is checked against the SQL, at
the interval starts the publisher actually recorded, including the generation
number the publish after the head erasure reuses (A2, A3, A7, A23 in part).
Also: the as-known-at set at the newest cut equals the current read (A12), and
a published revision whose lifecycle row is missing fails the request closed
(A16, repository side). The full I3 suite (#1685) is separate.

Gated like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-1684 -p 127.0.0.1:<port>:3306 \
        -e MYSQL_ROOT_PASSWORD_FILE=/run/pw mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<pw>@127.0.0.1:<port>' pytest -m integration \
        tests/portfolio_db/test_read_api_as_known_at_live_1684.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D102,D103,F401,F811

from __future__ import annotations

import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository
from portfolio_utils.portfolio_db.read_api.service import ReadService

from . import (
    test_activity_publisher_live as al,
    test_read_api_as_known_at_1684 as spec,
)
from .test_activity_lifecycle_live import INS, _forget, mal, revisions
from .test_ddl_live_smoke import _connect, _exec, _offline, applied, schemas, smoke
from .test_erasure_live import _erase, _store
from .test_erasure_repoint_live_1673 import _activity, _effective, _revision
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

US = timedelta(microseconds=1)
CSV_X, CSV_Y = "csv_import:file1:rowx", "csv_import:file1:rowy"
SNAP_Z = "snaptrade:bind1:acct1:zzzz"
LABEL = {CSV_X: spec.X, CSV_Y: spec.Y, SNAP_Z: spec.Z}


def _svc(w: World) -> ReadService:
    def connect():
        conn = _connect(w.s.cfg, w.s.core_db, *w.reader)
        conn.autocommit(False)
        return conn

    def ahead() -> datetime:
        """Reader clock an hour ahead: every recorded cut is settled, not future."""
        return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)

    return ReadService(PortfolioReadRepository(connect, w.s.core_db), clock=ahead)


class Example:
    """The worked example on the live schema; ``starts`` maps design instants."""

    def __init__(self, w: World) -> None:
        self.w = w
        w.link(w.account, "csv_import")
        self.rows: dict[str, al.ap.ActivityRevisionRow] = {}
        self.starts: dict[datetime, datetime] = {}
        self.gens: dict[int, str] = {}
        self.ids: dict[str, str] = {}
        self.control = control_for(w)
        self.epoch = 1

    def _publish(self, step, rows, source, ref):
        c = al.cand(self.w, rows, ref, epoch=self.epoch)
        if source != "snaptrade":
            c = replace(c, source_kind=source)
        time.sleep(0.002)  # distinct microsecond interval starts
        res = al.publish(self.w, c)
        assert res.outcome == "published", res
        for r in rows:
            self.rows[r.lineage_key] = r
            self.ids[al.lineage(self.w, r.lineage_key)[0][0]] = LABEL[r.lineage_key]
        self.gens[step] = res.generation_id
        start = _exec(
            self.w.admin(),
            "SELECT MIN(in_force_from) FROM canonical_generation_intervals"
            " WHERE generation_id=%s",
            (res.generation_id,),
        ).fetchone()[0]
        design = (spec.T1, spec.T2, spec.T3, spec.T4, spec.T5, None, spec.T7)
        self.starts[design[step - 1]] = start
        return res

    def row(self, key, units, day):
        return al.row(self.w, key, units=al.val(units), trade_date=day)

    def through(self, step: int) -> Example:
        fix = al.fix
        plan = {
            1: lambda: self._publish(
                1,
                [
                    self.row(CSV_X, "10", date(2026, 1, 5)),
                    self.row(CSV_Y, "5", date(2026, 1, 20)),
                ],
                "csv_import",
                "csv:1",
            ),
            2: lambda: self._publish(
                2, [fix(self.rows[CSV_X], units=al.val("12"))], "csv_import", "csv:2"
            ),
            3: lambda: self._publish(
                3, [self.row(SNAP_Z, "3", date(2026, 1, 28))], "snaptrade", "s:3"
            ),
            4: lambda: self._publish(
                4,
                [fix(self.rows[CSV_Y], lifecycle="cancelled")],
                "csv_import",
                "csv:4",
            ),
            5: lambda: self._publish(
                5, [fix(self.rows[SNAP_Z], units=al.val("4"))], "snaptrade", "s:5"
            ),
            6: self._erase,
            7: lambda: self._publish(
                7, [fix(self.rows[CSV_X], units=al.val("15"))], "csv_import", "csv:7"
            ),
        }
        for n in range(len(self.gens) + 1, step + 1):
            plan[n]()
        return self

    def _erase(self):
        time.sleep(0.002)
        res = _erase(self.w, self.control, _store(self.w))
        assert res["status"] == "erased", res
        self.epoch = self.control.current_epoch(self.w.owner)  # disconnect bumped it
        self.gens[6] = "erasure"
        self.starts[spec.E] = _exec(
            self.w.admin(),
            "SELECT in_force_from FROM canonical_generation_intervals"
            " WHERE account_id=%s AND resource='activities'"
            " AND opened_by='erasure_restore'",
            (self.w.account,),
        ).fetchone()[0]

    def k(self, design: datetime | None, default: datetime) -> datetime:
        return self.starts.get(design, default)


def _rows(env, ids) -> set[tuple[str, int, str]]:
    out = set()
    for r in env["data"]:
        units = Decimal(r["units"])
        out.add((ids[r["id"]], r["revision_no"], f"{units.normalize():f}"))
    return out


def _check(env, want, ids) -> None:
    if want in (spec.MISS, spec.ERASED):
        spec.check(env, want)
        return
    expected, *warning = want if isinstance(want, tuple) else (want,)
    assert _rows(env, ids) == expected
    assert env["cache_state"] == "hit"
    assert spec.codes(env) == list(warning)


def test_live_worked_example_every_cut_through_real_publisher_and_eraser(world):
    ex = Example(world)
    svc = _svc(world)
    for column, step in enumerate((5, 6, 7)):
        ex.through(step)
        ids = {**ex.ids}
        for (lo, hi), answers in spec.TABLE:
            want = answers[column]
            if want is None:
                continue
            first = ex.k(lo, ex.starts[spec.T1] - timedelta(seconds=1))
            end = ex.k(hi, datetime.now(timezone.utc).replace(tzinfo=None))
            for k in (first, end - US):
                env = svc.read_resource(
                    world.owner,
                    world.account,
                    "activities",
                    as_known_at=k.replace(tzinfo=timezone.utc),
                )
                _check(env, want, ids)
    # A23 (in part): the publish after the head erasure reused number 5
    no = _exec(
        world.admin(),
        "SELECT generation_no FROM canonical_generations WHERE id=%s",
        (ex.gens[7],),
    ).fetchone()[0]
    assert no == 5


def test_live_newest_cut_equals_the_current_read(world):
    ex = Example(world).through(7)
    svc = _svc(world)
    now = datetime.now(timezone.utc)
    known = svc.read_resource(world.owner, world.account, "activities", as_known_at=now)
    current = svc.read_resource(world.owner, world.account, "activities")
    assert known["data"] == current["data"] and len(known["data"]) == 1
    assert _rows(known, ex.ids) == {spec.X3}
    as_of = svc.read_resource(world.owner, world.account, "activities", as_of=now)
    assert as_of["data"] == known["data"]  # every trade date is before today


def test_live_missing_lifecycle_fails_closed_and_others_still_answer(world):
    w = world
    al.publish(
        w, al.cand(w, [al.row(w), al.row(w, al.KEY_B, trade_date=date(2026, 1, 2))])
    )
    svc = _svc(w)
    now = datetime.now(timezone.utc)
    assert (
        len(
            svc.read_resource(w.owner, w.account, "activities", as_known_at=now)["data"]
        )
        == 2
    )
    _forget(w, revisions(w, al.KEY_A))  # as if an old publisher wrote it
    with pytest.raises(errors.HistoryUnavailable):
        svc.read_resource(w.owner, w.account, "activities", as_known_at=now)
    other = svc.read_resource(
        w.owner, w.account, "activities", as_known_at=now, end_date=date(2026, 1, 3)
    )
    assert len(other["data"]) == 1  # a window that does not touch the cause


def test_live_as_known_at_refused_on_snapshots_and_another_owner(world):
    svc = _svc(world)
    now = datetime.now(timezone.utc)
    with pytest.raises(errors.InvalidRequest):
        svc.read_resource(world.owner, world.account, "positions", as_known_at=now)
    with pytest.raises(errors.NotFound):
        svc.read_resource(
            world.owner, "10000000-0000-4000-8000-0000000000ff", "activities",
            as_known_at=now,
        )  # fmt: skip


def _start_of(w: World, gid: str) -> datetime:
    return _exec(
        w.admin(),
        "SELECT MIN(in_force_from) FROM canonical_generation_intervals"
        " WHERE generation_id=%s",
        (gid,),
    ).fetchone()[0]


def test_live_a8_shared_activity_omitted_only_where_the_erased_revision_may_be_known(
    world,
):
    """3.4 on the SQL: S r1 (CSV g1), S r2 (SnapTrade g2), S r3 (CSV g3).

    The real eraser deletes g2 and S r2 (re-pointing S r3 to S r1, #1673); a
    CSV publish g2b between g2 and g3 gives a non-erased pick after the erased
    interval. Before t2 S is served at r1 (the erased revision was published
    after K); in [t2b, t3) S is omitted with ``erased_revisions_omitted``;
    from t3 S is served at r3.
    """
    w = world
    w.link(w.account, "csv_import")

    def publish(key, ref, source="csv_import", day=date(2026, 1, 3)):
        c = al.cand(w, [al.row(w, key, trade_date=day)], ref)
        if source != "snaptrade":
            c = replace(c, source_kind=source)
        time.sleep(0.002)
        return al.publish(w, c).generation_id

    g1 = publish("csv_import:f:p", "csv:1")
    g2 = publish("snaptrade:bind1:acct1:q", "s:2", "snaptrade")
    g2b = publish("csv_import:f:r", "csv:2b")
    g3 = publish("csv_import:f:u", "csv:3")
    starts = {g: _start_of(w, g) for g in (g1, g2, g2b, g3)}
    shared = _activity(w, "2026-01-02")
    s1 = _revision(w, shared, 1, g1, None, "csv_import")
    s2 = _revision(w, shared, 2, g2, s1, "snaptrade")
    s3 = _revision(w, shared, 3, g3, s2, "csv_import")
    _effective(w, shared, s3)
    admin = w.admin()  # lifecycles as a backfill session writes them
    _exec(
        admin,
        f"INSERT INTO {mal.SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())",
    )
    for rid in (s1, s2, s3):
        _exec(admin, INS, (rid, w.owner, "active", "backfill"))
    _exec(
        admin,
        f"UPDATE {mal.SESSIONS_TABLE} SET closed_at=NOW(6)"
        " WHERE connection_id=CONNECTION_ID()",
    )
    res = _erase(w, control_for(w), _store(w))
    assert res["status"] == "erased", res
    svc = _svc(w)

    def read(k: datetime):
        env = svc.read_resource(
            w.owner, w.account, "activities", as_known_at=k.replace(tzinfo=timezone.utc)
        )
        return {(r["id"], r["revision_no"]) for r in env["data"]}, spec.codes(env)

    before, codes = read(starts[g2] - US)
    assert (shared, 1) in before and codes == []
    omitted, codes = read(starts[g2b])
    assert shared not in {a for a, _ in omitted} and len(omitted) == 2
    assert codes == [spec.OMITTED]
    late, codes = read(starts[g3])
    assert (shared, 3) in late and codes == [spec.OMITTED]


def test_live_cancelled_pick_with_an_unexplained_gap_fails_closed(world):
    """Review fix: a cancelled pick that carries an unexplained gap is refused.

    S r1 active (g1), S r2 cancelled (g2), S r3 missing with no erased interval
    (a pre-#1643 erasure), S r4 active (g4); g3 is an unrelated publish. At
    K = START(g3) the pick is r2: the SQL must keep it (not drop it as
    cancelled) so the service answers ``history_unavailable``, never a ``hit``
    with S silently absent.
    """
    w = world
    w.link(w.account, "csv_import")

    def publish(key, ref):
        c = replace(
            al.cand(w, [al.row(w, key, trade_date=date(2026, 1, 3))], ref),
            source_kind="csv_import",
        )
        time.sleep(0.002)
        return al.publish(w, c).generation_id

    g1, g2, g3, g4 = (publish(f"csv_import:f:{n}", f"csv:{n}") for n in "1234")
    starts = {g: _start_of(w, g) for g in (g1, g2, g3, g4)}
    shared = _activity(w, "2026-01-02")
    s1 = _revision(w, shared, 1, g1, None, "csv_import")
    s2 = _revision(w, shared, 2, g2, s1, "csv_import")
    s4 = _revision(w, shared, 4, g4, s2, "csv_import")
    _effective(w, shared, s4)
    admin = w.admin()  # lifecycles as a backfill session writes them
    _exec(
        admin,
        f"INSERT INTO {mal.SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())",
    )
    for rid, lifecycle in ((s1, "active"), (s2, "cancelled"), (s4, "active")):
        _exec(admin, INS, (rid, w.owner, lifecycle, "backfill"))
    _exec(
        admin,
        f"UPDATE {mal.SESSIONS_TABLE} SET closed_at=NOW(6)"
        " WHERE connection_id=CONNECTION_ID()",
    )
    svc = _svc(w)

    def read(k: datetime, **kw):
        return svc.read_resource(
            w.owner,
            w.account,
            "activities",
            as_known_at=k.replace(tzinfo=timezone.utc),
            **kw,
        )

    for k in (starts[g3], starts[g2], starts[g4] - US):
        with pytest.raises(errors.HistoryUnavailable):
            read(k)
    # r1 (no gap to r2) and r4 are served; a window without S still answers
    assert (shared, 1) in {
        (r["id"], r["revision_no"]) for r in read(starts[g2] - US)["data"]
    }
    assert (shared, 4) in {
        (r["id"], r["revision_no"]) for r in read(starts[g4])["data"]
    }
    other = read(starts[g3], start_date=date(2026, 1, 3))
    assert other["cache_state"] == "hit" and len(other["data"]) == 3
