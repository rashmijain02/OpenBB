"""Opt-in live acceptance: activity as-known-at reads on MySQL 8.4 (#1685, #1653 I3).

Acceptance items of ``specs/gh-1653-activity-asof/design.md`` section 10 that
``test_read_api_as_known_at_live_1684`` does not already run on the live
schema: A2 (business cuts), A9, A10, A11, A13, A18 (EXPLAIN and the p95
budget), A23, A24, the pre-#1643 flag query (R1) and its gap refusal (R2,
including a cancelled pick whose tombstone precedes the owner's first written
interval). Writers are the real publisher and eraser where the design asks for
them; chains "written before #1643" are inserted as admin without intervals
and then filled by the real #1643 backfill. Every read runs as ``pdp_reader``.

Gated like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-1685 -p 127.0.0.1:<port>:3306 \
        --env-file <file with MYSQL_ROOT_PASSWORD> mysql:8.4
    PDP_DDL_SMOKE_HOST=127.0.0.1 PDP_DDL_SMOKE_PORT=<port> \
    PDP_DDL_SMOKE_PASSWORD=<from the file> pytest -m integration \
        tests/portfolio_db/test_read_api_as_known_at_live_1685.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D102,D103,F401,F811

from __future__ import annotations

import hashlib
import math
import time
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db.migrate_generation_intervals import (
    SQL_SESSION_CLOSE as BACKFILL_CLOSE,
    SQL_SESSION_OPEN as BACKFILL_OPEN,
)
from portfolio_utils.portfolio_db.publish import activities as ap
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.portfolio_db.read_api.repository import (
    PortfolioReadRepository,
    SqlSession,
)
from portfolio_utils.portfolio_db.read_api.service import ReadService

from . import (
    test_activity_publisher_live as al,
    test_read_api_as_known_at_1684 as spec,
)
from .test_activity_lifecycle_live import INS, mal
from .test_ddl_live_smoke import (
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_erasure_repoint_live_1673 import _activity, _effective, _revision
from .test_generation_intervals_live import _run_backfill
from .test_publish_fence_live import control_for
from .test_read_api_as_known_at_live_1684 import Example, _check, _rows, _svc
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

US = timedelta(microseconds=1)
UTC = timezone.utc
EST = timezone(timedelta(hours=-5))
OMITTED = spec.OMITTED
#: A18: server-side budget of one 100-row page at a mid-history cut (design 10).
P95_BUDGET_S = 0.300


def _utc(naive: datetime) -> datetime:
    return naive.replace(tzinfo=UTC)


def _start_of(w: World, gid: str) -> datetime:
    return _exec(
        w.admin(),
        "SELECT MIN(in_force_from) FROM canonical_generation_intervals"
        " WHERE generation_id=%s",
        (gid,),
    ).fetchone()[0]


def _gen_no(w: World, gid: str) -> int:
    return int(
        _exec(
            w.admin(),
            "SELECT generation_no FROM canonical_generations WHERE id=%s",
            (gid,),
        ).fetchone()[0]
    )


def _epoch(w: World, control) -> int:
    return control.current_epoch(w.owner)


def _publish(w: World, rows, ref, source="csv_import", epoch=1, **kw) -> str:
    c = al.cand(w, rows, ref, epoch=epoch)
    if source != "snaptrade":
        c = replace(c, source_kind=source)
    time.sleep(0.002)  # distinct microsecond interval starts
    res = al.publish(w, c, **kw)
    assert res.outcome == "published", res
    return res.generation_id


def _ids(w: World, *keys: str) -> dict[str, str]:
    """Activity id -> lineage key."""
    return {al.lineage(w, k)[0][0]: k for k in keys}


def _read(svc: ReadService, w: World, account: str | None = None, **kw):
    return svc.read_resource(w.owner, account or w.account, "activities", **kw)


def _seen(env, ids=None) -> set[tuple[str, int]]:
    ids = ids or {}
    return {(ids.get(r["id"], r["id"]), r["revision_no"]) for r in env["data"]}


# ---- chains written before #1643: admin rows, no intervals -------------------------


def _other_account(w: World, slug: str) -> str:
    admin = w.admin()
    hh = _household(admin, w.s.core_db, w.owner, f"h-{slug}")
    return _account(admin, w.s.core_db, w.owner, hh, f"Synthetic {slug} ...0001")


def _gen(  # pylint: disable=too-many-arguments
    w: World,
    account: str,
    no: int,
    published: datetime,
    superseded: datetime | None = None,
    *,
    effective: bool = False,
    resource: str = "activities",
) -> str:
    """One generation row as a pre-#1643 publisher left it (no interval)."""
    admin = w.admin()
    rid, gid = _uid(), _uid()
    _exec(
        admin,
        ap.SQL_INSERT_RECEIPT,
        (
            rid,
            w.owner,
            uuid.uuid4().hex * 2,
            "csv_import",
            ap.RECEIPT_TARGET,
            None,
            1,
            "{}",
            "committed",
            published,
        ),
    )
    _exec(
        admin,
        "INSERT INTO canonical_generations (id, owner_id, account_id, resource,"
        " generation_no, snapshot_id, receipt_id, valid_as_of, published_at,"
        " superseded_at, effective_marker) VALUES"
        " (%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,%s)",
        (
            gid,
            w.owner,
            account,
            resource,
            no,
            rid,
            published,
            published,
            superseded,
            1 if effective else None,
        ),
    )
    return gid


def _act(w: World, account: str, day: str) -> str:
    aid = _uid()
    _exec(
        w.admin(),
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date, status) VALUES (%s,%s,%s,'buy',%s,'effective')",
        (aid, w.owner, account, day),
    )
    return aid


def _lifecycles(w: World, rows) -> None:
    """Record ``(revision_id, lifecycle)`` as the lifecycle backfill does."""
    admin = w.admin()
    _exec(
        admin,
        f"INSERT INTO {mal.SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())",
    )
    cur = admin.cursor()
    cur.executemany(INS, [(rid, w.owner, lc, "backfill") for rid, lc in rows])
    _exec(
        admin,
        f"UPDATE {mal.SESSIONS_TABLE} SET closed_at=NOW(6)"
        " WHERE connection_id=CONNECTION_ID()",
    )


def _tombstone(w: World, erased_at: datetime) -> None:
    """Insert a tombstone of an erasure that ran before #1643 (no interval trace)."""
    _exec(
        w.admin(),
        "INSERT INTO erasure_tombstones (id, owner_id, provider, binding_id,"
        " secret_ref_sha256, preview_sha256, erased_counts, erased_at)"
        " VALUES (%s,%s,'snaptrade',%s,%s,%s,'{}',%s)",
        (_uid(), w.owner, _uid(), "a" * 64, "b" * 64, erased_at),
    )


def _backfill(w: World) -> None:
    mp = pytest.MonkeyPatch()
    try:
        _run_backfill(w, mp, "--apply", "--yes")
    finally:
        mp.undo()


def _intervals(w: World, account: str) -> list[tuple]:
    return list(
        _exec(
            w.admin(),
            "SELECT generation_id, in_force_from, in_force_to, opened_by"
            " FROM canonical_generation_intervals WHERE owner_id=%s"
            " AND account_id=%s AND resource='activities' ORDER BY in_force_from",
            (w.owner, account),
        ).fetchall()
    )


def _horizon(w: World, account: str, k: datetime) -> dict:
    conn = w.reader_conn()
    try:
        return SqlSession(conn.cursor()).activity_horizon(w.owner, account, k)
    finally:
        conn.close()


def _day(n: int) -> datetime:
    return datetime(2026, 2, n, 10)


# ---- A2: the business-cut examples on the live schema ------------------------------


def test_a2_live_business_cut_examples(world):
    ex = Example(world)
    svc = _svc(world)
    ex.through(5)
    t3, t4 = ex.starts[spec.T3], ex.starts[spec.T4]
    # both parameters: X r2, Y r1 known at t3 by trade date 2026-01-25 (Z, traded
    # 2026-01-28 and known at t3, is outside the business cut)
    jan25 = datetime(2026, 1, 25, 12, tzinfo=EST)
    env = _read(svc, world, as_of=jan25, as_known_at=_utc(t3))
    _check(env, {spec.X2, spec.Y1}, ex.ids)
    assert env["meta"]["business_date"] == "2026-01-25"
    # as_of alone inside [t4, t5): K := T, D(T) in the caller's offset
    t = _utc(t4 + US).astimezone(EST)
    env = _read(svc, world, as_of=t)
    _check(env, {spec.X2, spec.Z1}, ex.ids)
    assert env["meta"]["business_date"] == t.date().isoformat()
    ex.through(7)
    _check(_read(svc, world, as_of=t), ({spec.X2}, OMITTED), ex.ids)
    # as_of alone before t1 (2026-01-25T17:00Z): miss
    _check(_read(svc, world, as_of=jan25), spec.MISS, ex.ids)
    env = _read(svc, world, as_of=jan25, as_known_at=_utc(ex.starts[spec.T2] + US))
    _check(env, {spec.X2, spec.Y1}, ex.ids)


# ---- A9, A10: clock step back and same-microsecond intervals ----------------------


def test_a9_live_clock_step_back_is_known_only_from_its_clamped_start(world):
    w = world
    w.link(w.account, "csv_import")
    x = al.row(w, "csv_import:f:x", trade_date=date(2026, 1, 5))
    g1 = _publish(w, [x], "csv:1")
    time.sleep(0.05)
    g2 = _publish(w, [al.row(w, "csv_import:f:y", trade_date=date(2026, 1, 6))], "y")
    s0, s1 = _start_of(w, g1), _start_of(w, g2)
    s2 = s0 + (s1 - s0) / 2  # the clock stepped back between the two publishes
    g3 = _publish(w, [al.fix(x, units=al.val("12"))], "csv:3", now=lambda: _utc(s2))
    published = _exec(
        w.admin(), "SELECT published_at FROM canonical_generations WHERE id=%s", (g3,)
    ).fetchone()[0]
    assert (published, _start_of(w, g3)) == (s2, s1)  # stamp kept, interval clamped
    ids = _ids(w, "csv_import:f:x", "csv_import:f:y")
    svc = _svc(w)
    for k in (s2, s1 - US):
        env = _read(svc, w, as_known_at=_utc(k))
        assert _seen(env, ids) == {("csv_import:f:x", 1)}
        assert env["cache_state"] == "hit" and spec.codes(env) == []
        # the snapshot pick agrees (generation 1) and is not a rollback
        assert env["meta"]["generation"]["number"] == 1
        assert env["meta"]["generation"]["rolled_back"] is False
    env = _read(svc, w, as_known_at=_utc(s1))
    assert _seen(env, ids) == {("csv_import:f:x", 2), ("csv_import:f:y", 1)}


def test_a10_live_same_microsecond_intervals_both_known_at_t_neither_before(world):
    w = world
    w.link(w.account, "csv_import")
    g1 = _publish(w, [al.row(w, "csv_import:f:z", trade_date=date(2026, 1, 4))], "z")
    t = _start_of(w, g1) + timedelta(milliseconds=10)
    keys = ("csv_import:f:x", "csv_import:f:y")
    for n, key in enumerate(keys):
        gid = _publish(
            w,
            [al.row(w, key, trade_date=date(2026, 1, 5 + n))],
            key,
            now=lambda: _utc(t),
        )
        assert _start_of(w, gid) == t
    ids = _ids(w, "csv_import:f:z", *keys)
    svc = _svc(w)
    env = _read(svc, w, as_known_at=_utc(t))
    assert _seen(env, ids) == {(k, 1) for k in ("csv_import:f:z", *keys)}
    assert _seen(_read(svc, w, as_known_at=_utc(t - US)), ids) == {
        ("csv_import:f:z", 1)
    }


# ---- A11: backfilled intervals, and a backfill row between two pages ----------------


def test_a11_live_backfilled_chain_reads_like_written_and_backfill_between_pages(
    world,
):
    w = world
    acct = _other_account(w, "a11")
    t1, t2, t3 = _day(1), _day(2), _day(3)
    g1 = _gen(w, acct, 1, t1, t2)
    g2 = _gen(w, acct, 2, t2, t3)
    g3 = _gen(w, acct, 3, t3, effective=True)
    x, y, z = (_act(w, acct, f"2026-01-0{n}") for n in (5, 6, 7))
    x1 = _revision(w, x, 1, g1, None, "csv_import")
    y1 = _revision(w, y, 1, g1, None, "csv_import")
    x2 = _revision(w, x, 2, g2, x1, "csv_import")
    z1 = _revision(w, z, 1, g2, None, "csv_import")
    y2 = _revision(w, y, 2, g3, y1, "csv_import")
    _lifecycles(
        w,
        [(x1, "active"), (y1, "active"), (x2, "active"), (z1, "active")]
        + [(y2, "cancelled")],
    )
    for aid, rid in ((x, x2), (y, y2), (z, z1)):
        _effective(w, aid, rid)
    assert _intervals(w, acct) == []
    _backfill(w)
    assert _intervals(w, acct) == [
        (g1, t1, t2, "backfill"),
        (g2, t2, t3, "backfill"),
        (g3, t3, None, "backfill"),
    ]
    svc = _svc(w)
    want = [
        (t1 - US, None),
        (t1, {(x, 1), (y, 1)}),
        (t2 - US, {(x, 1), (y, 1)}),
        (t2, {(x, 2), (y, 1), (z, 1)}),
        (t3, {(x, 2), (z, 1)}),
    ]
    for k, rows in want:
        env = _read(svc, w, acct, as_known_at=_utc(k))
        if rows is None:
            assert env["cache_state"] == "miss" and env["data"] is None
        else:
            assert _seen(env) == rows and env["cache_state"] == "hit"
            assert spec.codes(env) == []
    # a backfill row before the chain's first interval lands between two pages
    first = _read(svc, w, acct, as_known_at=_utc(t3), limit=1)
    assert len(first["data"]) == 1
    g0 = _gen(w, acct, 0, t1 - timedelta(hours=1), t1)
    admin = w.admin()
    _exec(admin, BACKFILL_OPEN)
    _exec(
        admin,
        "INSERT INTO canonical_generation_intervals (owner_id, account_id, resource,"
        " generation_id, generation_no, in_force_from, in_force_to, opened_by)"
        " VALUES (%s,%s,'activities',%s,0,%s,%s,'backfill')",
        (w.owner, acct, g0, t1 - timedelta(hours=1), t1),
    )
    _exec(admin, BACKFILL_CLOSE)
    with pytest.raises(errors.GenerationChanged):
        _read(
            svc,
            w,
            acct,
            as_known_at=_utc(t3),
            cursor=first["pagination"]["next_cursor"],
            limit=1,
        )


# ---- A13, A23: number reuse after a head erasure, paging across publishes -----------


def _reuse_world(w: World) -> dict:
    """g1 CSV (X, Y, Z), g2 SnapTrade head (W), real erasure, then K = E."""
    w.link(w.account, "csv_import")
    rows = {
        k: al.row(w, f"csv_import:f:{k}", trade_date=date(2026, 1, n))
        for k, n in (("x", 5), ("y", 6), ("z", 7))
    }
    g1 = _publish(w, list(rows.values()), "csv:1")
    g2 = _publish(
        w,
        [al.row(w, "snaptrade:bind1:acct1:w", trade_date=date(2026, 1, 8))],
        "s:2",
        "snaptrade",
    )
    time.sleep(0.002)
    control = control_for(w)
    res = _erase(w, control, _store(w))
    assert res["status"] == "erased", res
    restore = _exec(
        w.admin(),
        "SELECT in_force_from FROM canonical_generation_intervals"
        " WHERE account_id=%s AND resource='activities'"
        " AND opened_by='erasure_restore'",
        (w.account,),
    ).fetchone()[0]
    ids = {al.lineage(w, r.lineage_key)[0][0]: k for k, r in rows.items()}
    return {
        "g1": g1,
        "g2": g2,
        "E": restore,
        "rows": rows,
        "ids": ids,
        "control": control,
    }


def test_a23_live_number_reuse_after_head_erasure_is_known_from_its_own_start(world):
    w = world
    r = _reuse_world(w)
    g3 = _publish(
        w,
        [al.fix(r["rows"]["x"], units=al.val("12"))],
        "csv:3",
        epoch=_epoch(w, r["control"]),
    )
    erased = _exec(
        w.admin(),
        "SELECT generation_no FROM canonical_generation_intervals WHERE account_id=%s"
        " AND resource='activities' AND generation_id IS NULL",
        (w.account,),
    ).fetchall()
    assert _gen_no(w, g3) == 2 and erased == ((2,),)  # the erased number, reused
    t3 = _start_of(w, g3)
    svc = _svc(w)
    for k in (r["E"], t3 - US):
        env = _read(svc, w, as_known_at=_utc(k))
        assert _seen(env, r["ids"]) == {("x", 1), ("y", 1), ("z", 1)}
        assert spec.codes(env) == [OMITTED]
    env = _read(svc, w, as_known_at=_utc(t3))
    assert _seen(env, r["ids"]) == {("x", 2), ("y", 1), ("z", 1)}
    assert spec.codes(env) == [OMITTED]


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a13_live_walking_a_settled_cut_survives_publishes_between_pages(world, limit):
    w = world
    r = _reuse_world(w)
    svc = _svc(w)
    k = _utc(r["E"])
    seen, cursor, n = [], None, 0
    while True:
        env = _read(svc, w, as_known_at=k, cursor=cursor, limit=limit)
        assert env["cache_state"] == "hit" and spec.codes(env) == [OMITTED]
        seen += [(r["ids"][d["id"]], d["revision_no"]) for d in env["data"]]
        cursor = env["pagination"]["next_cursor"]
        if cursor is None:
            break
        n += 1  # a publish after K between pages; the first reuses number 2
        gid = _publish(
            w,
            [al.fix(r["rows"]["y"], units=al.val(str(20 + n)))],
            f"csv:{n + 2}",
            epoch=_epoch(w, r["control"]),
        )
        r["rows"]["y"] = al.fix(r["rows"]["y"], units=al.val(str(20 + n)))
        if n == 1:
            assert _gen_no(w, gid) == 2
    assert seen == [("x", 1), ("y", 1), ("z", 1)]
    assert n == math.ceil(3 / limit) - 1


def test_a13_live_erasure_between_pages_refuses_the_next_page(world):
    ex = Example(world).through(5)
    svc = _svc(world)
    k = _utc(ex.starts[spec.T4])
    first = _read(svc, world, as_known_at=k, limit=1)
    assert len(first["data"]) == 1 and first["pagination"]["next_cursor"]
    ex.through(6)
    with pytest.raises(errors.GenerationChanged):
        _read(
            svc,
            world,
            as_known_at=k,
            cursor=first["pagination"]["next_cursor"],
            limit=1,
        )


# ---- A24, R1: erasure before #1643 --------------------------------------------------


def _pre_1643_world(w: World) -> dict:
    """Pre-#1643 history, as the #1643 backfill finds it.

    Chain A: g1 CSV at t1 (X r1, S r1), g2 SnapTrade at t2 (S r2, erased by
    the pre-#1643 eraser together with g2: no row, no interval left), g3 CSV
    at t3 (X r2, S r3, which the erasure re-pointed to S r1). Chain B: g1 CSV
    (C r1), g2 CSV (C r2 cancelled): empty at every cut after t2. Erasure at
    E after t3; the owner has no written interval.
    """
    t1, t2, t3, e = _day(1), _day(2), _day(3), _day(6)
    a, b = _other_account(w, "a24a"), _other_account(w, "a24b")
    g1, g3 = _gen(w, a, 1, t1, t3), _gen(w, a, 3, t3, effective=True)
    x, s = _act(w, a, "2026-01-05"), _act(w, a, "2026-01-10")
    x1 = _revision(w, x, 1, g1, None, "csv_import")
    s1 = _revision(w, s, 1, g1, None, "csv_import")
    x2 = _revision(w, x, 2, g3, x1, "csv_import")
    s3 = _revision(w, s, 3, g3, s1, "csv_import")
    b1, b2 = _gen(w, b, 1, t1, t2), _gen(w, b, 2, t2, effective=True)
    c = _act(w, b, "2026-01-05")
    c1 = _revision(w, c, 1, b1, None, "csv_import")
    c2 = _revision(w, c, 2, b2, c1, "csv_import")
    _lifecycles(
        w,
        [(x1, "active"), (s1, "active"), (x2, "active"), (s3, "active")]
        + [(c1, "active"), (c2, "cancelled")],
    )
    for aid, rid in ((x, x2), (s, s3), (c, c2)):
        _effective(w, aid, rid)
    _tombstone(w, e)
    _backfill(w)
    assert [i[0] for i in _intervals(w, a)] == [g1, g3]  # no erased interval
    return {"a": a, "b": b, "x": x, "s": s, "t": (t1, t2, t3, e)}


def test_a24_live_pre_1643_erasure_labels_answers_and_refuses_the_gap(world):
    w = world
    p = _pre_1643_world(w)
    t1, t2, t3, e = p["t"]
    x, s = p["x"], p["s"]
    svc = _svc(w)
    assert int(_horizon(w, p["a"], _day(2))["erased_before"]) == 1
    assert int(_horizon(w, p["a"], _day(2))["erased"]) == 0
    # K in [t2, E): S r1 -> S r3 is a gap with no erased interval: refused
    for k in (t1, t2, t3 - US):
        with pytest.raises(errors.HistoryUnavailable):
            _read(svc, w, p["a"], as_known_at=_utc(k))
    # a window without S answers, labelled incomplete (p = 1, e(K) = 0)
    env = _read(svc, w, p["a"], as_known_at=_utc(t2), end_date=date(2026, 1, 9))
    assert _seen(env) == {(x, 1)} and spec.codes(env) == [OMITTED]
    for k in (t3, e - US, e):
        env = _read(svc, w, p["a"], as_known_at=_utc(k))
        assert _seen(env) == {(x, 2), (s, 3)} and env["cache_state"] == "hit"
        assert spec.codes(env) == [OMITTED]
    # an otherwise empty first page with no business cut is never verified-empty
    for k in (t2, e):
        env = _read(svc, w, p["b"], as_known_at=_utc(k))
        assert (env["data"], env["cache_state"]) == ([], "hit")
        assert spec.codes(env) == [OMITTED]


def test_r1_live_flag_is_cleared_by_a_written_interval_on_any_chain(world):
    """R1: p compares the tombstone with the owner's earliest *written*
    interval on any chain (here a positions chain of another account), not
    only with the activities chain being read.
    """
    w = world
    p = _pre_1643_world(w)
    t1, t2, _t3, e = p["t"]
    other = _other_account(w, "r1")
    gid = _gen(w, other, 1, t1, resource="positions", effective=True)
    svc = _svc(w)
    env = _read(svc, w, p["b"], as_known_at=_utc(t2))
    assert spec.codes(env) == [OMITTED]
    _exec(
        w.admin(),
        "INSERT INTO canonical_generation_intervals (owner_id, account_id, resource,"
        " generation_id, generation_no, in_force_from, opened_by)"
        " VALUES (%s,%s,'positions',%s,1,%s,'publish')",
        (w.owner, other, gid, e - timedelta(days=1)),
    )
    assert int(_horizon(w, p["b"], _day(2))["erased_before"]) == 0
    env = _read(svc, w, p["b"], as_known_at=_utc(t2))
    assert (env["data"], env["cache_state"], spec.codes(env)) == (
        [],
        "verified-empty",
        [],
    )
    # the unexplained gap still fails closed without the flag
    with pytest.raises(errors.HistoryUnavailable):
        _read(svc, w, p["a"], as_known_at=_utc(t2))
    # a tombstone before that written interval sets it again
    _tombstone(w, e - timedelta(days=2))
    assert int(_horizon(w, p["b"], _day(2))["erased_before"]) == 1
    assert spec.codes(_read(svc, w, p["b"], as_known_at=_utc(t2))) == [OMITTED]


# ---- R2 on the live schema: a served gap with the flag set --------------------------


@pytest.mark.parametrize("lifecycle", ["active", "cancelled"])
def test_r2_live_gap_with_a_tombstone_before_the_first_written_interval(
    world, lifecycle
):
    """S r1 (CSV g1, ``lifecycle``), S r2 (SnapTrade g2, erased by the real
    eraser), S r3 (CSV g3). Before t2 the erased interval starts after K, so
    the gap r1 -> r3 is explained and not an omission: S is served at r1
    (active) or simply absent (cancelled). Once a tombstone older than the
    owner's first written interval is on record (p = 1, a cancelled pick is
    the #1684 review case), the gap is not provable: ``history_unavailable``.
    """
    w = world
    w.link(w.account, "csv_import")
    day = date(2026, 1, 3)
    g1 = _publish(w, [al.row(w, "csv_import:f:p", trade_date=day)], "csv:1")
    g2 = _publish(
        w, [al.row(w, "snaptrade:bind1:acct1:q", trade_date=day)], "s:2", "snaptrade"
    )
    g3 = _publish(w, [al.row(w, "csv_import:f:u", trade_date=day)], "csv:3")
    starts = {g: _start_of(w, g) for g in (g1, g2, g3)}
    shared = _activity(w, "2026-01-02")
    s1 = _revision(w, shared, 1, g1, None, "csv_import")
    s2 = _revision(w, shared, 2, g2, s1, "snaptrade")
    s3 = _revision(w, shared, 3, g3, s2, "csv_import")
    _effective(w, shared, s3)
    _lifecycles(w, [(s1, lifecycle), (s2, "active"), (s3, "active")])
    res = _erase(w, control_for(w), _store(w))
    assert res["status"] == "erased", res
    svc = _svc(w)
    k = _utc(starts[g2] - US)
    env = _read(svc, w, as_known_at=k)
    served = {(shared, 1)} if lifecycle == "active" else set()
    assert {i for i in _seen(env) if i[0] == shared} == served
    assert spec.codes(env) == [] and len(env["data"]) == 1 + len(served)
    assert int(_horizon(w, w.account, k.replace(tzinfo=None))["erased_before"]) == 0
    _tombstone(w, starts[g1] - timedelta(seconds=1))
    assert int(_horizon(w, w.account, k.replace(tzinfo=None))["erased_before"]) == 1
    with pytest.raises(errors.HistoryUnavailable):
        _read(svc, w, as_known_at=k)
    # a window without S still answers, labelled
    env = _read(svc, w, as_known_at=k, start_date=day)
    assert len(env["data"]) == 1 and spec.codes(env) == [OMITTED]
    # after S r3's start the pick has no gap: served at r3 with the flag
    env = _read(svc, w, as_known_at=_utc(starts[g3]))
    assert (shared, 3) in _seen(env) and spec.codes(env) == [OMITTED]


# ---- A18: plan and p95 on 20k activities x 3 revisions, 2k generations --------------

N_ACT, N_GEN, PAGE, RUNS = 20_000, 2_000, 100, 50


def _many(cur, sql: str, rows, chunk: int = 2000) -> None:
    """Multi-row INSERTs (every value a placeholder, so pymysql batches them)."""
    for i in range(0, len(rows), chunk):
        cur.executemany(sql, rows[i : i + chunk])


def _bulk_account(w: World) -> tuple[str, list[datetime]]:
    """Build an account: 2k written generations, 20k activities x 3 revisions.

    Activity j appears in generation a(j) = j * (N_GEN - 3) // N_ACT and is
    corrected in a(j) + 1 and a(j) + 2; trade dates are spread over five years
    independently of j, so a mid-history page scans activities not yet known.
    Loaded in one transaction (one commit, not one per row).
    """
    acct = _other_account(w, "a18")
    t0 = datetime(2025, 1, 1)
    starts = [t0 + timedelta(minutes=i) for i in range(N_GEN)]
    gens = [str(uuid.UUID(int=(3 << 120) + i)) for i in range(N_GEN)]
    receipts = [str(uuid.UUID(int=(4 << 120) + i)) for i in range(N_GEN)]
    admin = w.admin()
    admin.autocommit(False)
    cur = admin.cursor()
    _many(
        cur,
        ap.SQL_INSERT_RECEIPT,
        [
            (rid, w.owner, uuid.uuid4().hex * 2, "csv_import", ap.RECEIPT_TARGET)
            + (None, 1, "{}", "committed", at)
            for rid, at in zip(receipts, starts)
        ],
    )
    _many(
        cur,
        "INSERT INTO canonical_generations (id, owner_id, account_id, resource,"
        " generation_no, snapshot_id, receipt_id, valid_as_of, published_at,"
        " superseded_at, effective_marker) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [
            (gid, w.owner, acct, "activities", i + 1, None, rid, at, at)
            + (None if i == N_GEN - 1 else starts[i + 1], 1 if i == N_GEN - 1 else None)
            for i, (gid, rid, at) in enumerate(zip(gens, receipts, starts))
        ],
    )
    for i, (gid, at) in enumerate(zip(gens, starts)):  # as the publisher moves them
        if i:
            cur.execute(
                "UPDATE canonical_generation_intervals SET in_force_to=%s"
                " WHERE owner_id=%s AND account_id=%s AND resource='activities'"
                " AND in_force_to IS NULL",
                (at, w.owner, acct),
            )
        cur.execute(
            "INSERT INTO canonical_generation_intervals (owner_id, account_id,"
            " resource, generation_id, generation_no, in_force_from, opened_by)"
            " VALUES (%s,%s,'activities',%s,%s,%s,'publish')",
            (w.owner, acct, gid, i + 1, at),
        )
    acts, revs, lcs, eff = [], [], [], []
    for j in range(N_ACT):
        aid = str(uuid.UUID(int=(1 << 120) + j))
        day = date(2021, 1, 1) + timedelta(days=(j * 7919) % 1826)
        acts.append((aid, w.owner, acct, "buy", day, "effective"))
        a = j * (N_GEN - 3) // N_ACT
        prev = None
        for n in range(3):
            rid = str(uuid.UUID(int=(2 << 120) + j * 3 + n))
            at = starts[a + n]
            sha = hashlib.sha256(rid.encode()).hexdigest()
            revs.append(
                (rid, w.owner, aid, n + 1, at, at, "BUY", 100 + n, "value", "USD")
                + (sha, prev, gens[a + n])
            )
            lcs.append((rid, w.owner, "active", "backfill"))
            prev = rid
        eff.append((prev, aid))
    _many(
        cur,
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date, status) VALUES (%s,%s,%s,%s,%s,%s)",
        acts,
    )
    _many(
        cur,
        "INSERT INTO activity_revisions (id, owner_id, activity_id, revision_no,"
        " valid_as_of, observed_at, original_type, amount, amount_state,"
        " currency, content_sha256, supersedes_revision_id, generation_id)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        revs,
    )
    cur.execute(
        f"INSERT INTO {mal.SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())"
    )
    _many(cur, INS, lcs)
    cur.execute(
        f"UPDATE {mal.SESSIONS_TABLE} SET closed_at=NOW(6)"
        " WHERE connection_id=CONNECTION_ID()"
    )
    cur.executemany("UPDATE activities SET effective_revision_id=%s WHERE id=%s", eff)
    admin.commit()
    admin.autocommit(True)
    cur.execute(
        "ANALYZE TABLE activities, activity_revisions, canonical_generation_intervals,"
        " canonical_generations, activity_revision_lifecycles"
    )
    cur.fetchall()
    return acct, starts


class _Explain:
    """A cursor that runs ``EXPLAIN`` of each statement instead of it."""

    def __init__(self, cur) -> None:
        self._cur = cur

    def execute(self, sql, args=None):
        return self._cur.execute("EXPLAIN " + sql, args)

    def __getattr__(self, name):
        return getattr(self._cur, name)


def test_a18_live_plan_uses_indexes_and_p95_page_within_budget(world):
    w = world
    acct, starts = _bulk_account(w)
    k = starts[N_GEN // 2]
    conn = w.reader_conn()
    try:
        plan = SqlSession(_Explain(conn.cursor())).activities_known(
            w.owner, acct, k, None, None, None, PAGE, flagged=False
        )
    finally:
        conn.close()
    by_alias: dict[str, list[dict]] = {}
    for row in plan:
        by_alias.setdefault(row["table"], []).append(row)
    print(  # noqa: T201
        "A18 EXPLAIN:",
        [(r["table"], r["type"], r["key"], r["Extra"]) for r in plan],
    )
    # every finding is collected, so the timing below is always measured
    problems = []
    if {r["key"] for r in by_alias["a"]} != {"idx_activities_account_trade_date"}:
        problems.append(f"activities read via {[r['key'] for r in by_alias['a']]}")
    revision_aliases = {"r", "q", "n", "m"} & set(by_alias)
    interval_aliases = {"k1", "k2", "s1", "s2", "s3", "s4", "s5", "s6", "x", "y", "z"}
    for alias, rows in by_alias.items():
        for row in rows:
            if alias in revision_aliases | interval_aliases and row["type"] == "ALL":
                problems.append(f"full scan of {alias}")
    if not any(
        r["key"] == "uq_activity_revisions"
        for alias in revision_aliases
        for r in by_alias[alias]
    ):
        problems.append("uq_activity_revisions unused")
    interval_keys = {
        r["key"] for alias in interval_aliases & set(by_alias) for r in by_alias[alias]
    }
    if not any("generation_id" in (key or "") for key in interval_keys):
        problems.append(f"interval generation_id index unused: {interval_keys}")

    svc = _svc(w)
    for _ in range(5):  # warm up
        env = _read(svc, w, acct, as_known_at=_utc(k), limit=PAGE)
    assert len(env["data"]) == PAGE and env["cache_state"] == "hit"
    times = []
    for _ in range(RUNS):
        began = time.perf_counter()
        _read(svc, w, acct, as_known_at=_utc(k), limit=PAGE)
        times.append(time.perf_counter() - began)
    times.sort()
    p95 = times[math.ceil(0.95 * RUNS) - 1]
    print(  # noqa: T201
        f"A18 page of {PAGE} at mid-history K: p50={times[RUNS // 2] * 1000:.1f} ms"
        f" p95={p95 * 1000:.1f} ms max={times[-1] * 1000:.1f} ms"
    )
    if p95 > P95_BUDGET_S:
        problems.append(f"p95 {p95 * 1000:.1f} ms over budget")
    assert not problems, problems
