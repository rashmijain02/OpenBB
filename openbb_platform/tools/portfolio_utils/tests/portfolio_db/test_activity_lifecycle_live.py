"""Opt-in live test: activity revision lifecycle on MySQL 8.4 (#1683, #1653 I1).

Runs every canonical migration (``migrate_activity_lifecycle`` included) on a
THROWAWAY server through the FS-028 ``world`` fixture, publishes and erases as
the restricted roles, and runs the lifecycle backfill as ``pdp_migrator``:

* A26: the side table's ``BEFORE INSERT`` trigger refuses a ``publisher`` row
  whose revision is not of the chain head, not the effective revision, or
  whose lifecycle contradicts ``activities.status``.
* A17: the backfill proves the lifecycle from values **read back from MySQL**
  at the maximum stored precision (every DECIMAL at its full scale, zero scale,
  negative, trailing zeros, microsecond instants, ``trade_at`` NULL and not,
  non-ASCII text), for every pinned publisher version; a tampered row stays
  unrecorded (``lifecycle_unprovable``); the gate (migrator session of the
  calling connection, closed flag) and ``activity_revisions`` immutability.
* A25: two pre-#1643 activities generations at the same ``published_at`` both
  get an interval from the #1643 backfill (zero-length kept).
* A16 (repository side): a published revision without a lifecycle row is
  visible to ``pdp_reader`` through the side table (missing row), and the
  reader holds the erasure-time columns the pre-#1643 flag needs, never
  ``erased_counts``.
* Erasure deletes the lifecycle rows of the revisions it erases, keeps CSV
  ones, and its guard refuses a CSV row even for the eraser.

Gated like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-1683 -p 127.0.0.1:34683:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34683' pytest -m integration \
        tests/portfolio_db/test_activity_lifecycle_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals,too-many-statements
# ruff: noqa: S101,S608,D103,F401,F811

from __future__ import annotations

import dataclasses
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pymysql
import pytest
from portfolio_utils.portfolio_db import (
    migrate_activity_lifecycle as mal,
    migrate_erasure_lifecycle_guard as mlg,
    migrate_generation_intervals as mg,
)
from portfolio_utils.portfolio_db.publish import activities as ap

from . import test_activity_publisher_live as al
from .test_ddl_live_smoke import (
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _rejected,
    _scoped,
    _uid,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_erasure_repoint_live_1673 import _activity, _effective, _revision
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

ER_SIGNAL, ER_TABLE, ER_COLUMN = 1644, 1142, 1143
SIDE = mal.TABLE
INS = (
    f"INSERT INTO {SIDE} (revision_id, owner_id, lifecycle, recorded_by)"
    " VALUES (%s,%s,%s,%s)"
)


def _errno(conn, sql: str, args=None) -> int:
    with pytest.raises(pymysql.MySQLError) as info:
        _exec(conn, sql, args)
    conn.rollback()
    return int(info.value.args[0])


def lifecycles(w: World) -> dict[str, tuple[str, str]]:
    return {
        r[0]: (r[1], r[2])
        for r in _exec(
            w.admin(), f"SELECT revision_id, lifecycle, recorded_by FROM {SIDE}"
        ).fetchall()
    }


def revisions(w: World, key: str) -> list[str]:
    act, revs = al.lineage(w, key)
    del act
    return [r[0] for r in revs]


def _forget(w: World, revision_ids) -> None:
    """Remove lifecycle rows as if an old publisher wrote these revisions.

    Only possible for SnapTrade-derived revisions (the erasure guard), and
    since #1704 only inside a revision delete: the administrator forges the
    trigger's record around the delete (no role but the definer can).
    """
    admin = w.admin()
    for rid in revision_ids:
        _exec(
            admin,
            f"INSERT INTO {mlg.DELETIONS} (revision_id, owner_id) VALUES (%s,%s)",
            (rid, w.owner),
        )
        _exec(admin, f"DELETE FROM {SIDE} WHERE revision_id=%s", (rid,))
        _exec(admin, f"DELETE FROM {mlg.DELETIONS} WHERE revision_id=%s", (rid,))


def _run_backfill(w: World, monkeypatch, *args: str, code: int = 0) -> list[str]:
    monkeypatch.setattr(
        mal, "MIGRATION", dataclasses.replace(mal.MIGRATION, database=w.s.core_db)
    )

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    lines: list[str] = []
    assert mal.run(["--backfill", *args], connect=connect, out=lines.append) == code
    return lines


def _apply_revokes(w: World) -> None:
    lines: list[str] = []
    assert mal.run(["--emit-revokes"], out=lines.append) == 0
    admin = w.admin()
    for stmt in _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db):
        _exec(admin, stmt)


def _revision_update_refused(w: World, rid: str) -> None:
    """``activity_revisions`` stays committed evidence (its trigger untouched)."""
    assert (
        _errno(
            w.admin(),
            "UPDATE activity_revisions SET description='x' WHERE id=%s",
            (rid,),
        )
        == ER_SIGNAL
    )


# ---- publisher rows and A26 ---------------------------------------------------------


def test_publisher_records_lifecycles_and_trigger_refuses_the_rest(world: World):
    w = world
    r1 = al.row(w)
    al.publish(w, al.cand(w, [r1, al.row(w, al.KEY_B)]))
    cancel = al.fix(r1, lifecycle="cancelled")
    al.publish(w, al.cand(w, [cancel], "batch:2"))
    back = al.fix(cancel, lifecycle="active")
    al.publish(w, al.cand(w, [back], "batch:3"))
    a_revs, b_revs = revisions(w, al.KEY_A), revisions(w, al.KEY_B)
    life = lifecycles(w)
    assert [life[r][0] for r in a_revs] == ["active", "cancelled", "active"]
    assert life[b_revs[0]] == ("active", "publisher")
    assert len(life) == 4

    pconn = w.publisher()
    admin = w.admin()
    try:

        def refused(rid: str, lifecycle: str, by: str = "publisher") -> str:
            msg = _rejected(pconn, INS, (rid, w.owner, lifecycle, by), code=ER_SIGNAL)
            pconn.rollback()
            return msg

        # (1) B's revision 1 is effective with status 'effective', but its
        # generation is no longer the chain head
        _forget(w, [b_revs[0]])
        assert "not of the chain head" in refused(b_revs[0], "active")
        # (2) A's head revision, with the pointer moved back to revision 1
        _forget(w, [a_revs[2]])
        _exec(
            admin,
            "UPDATE activities a JOIN activity_revisions r ON r.activity_id = a.id"
            " SET a.effective_revision_id=%s WHERE r.id=%s",
            (a_revs[0], a_revs[2]),
        )
        assert "not the effective revision" in refused(a_revs[2], "active")
        _exec(
            admin,
            "UPDATE activities a JOIN activity_revisions r ON r.activity_id = a.id"
            " SET a.effective_revision_id=%s WHERE r.id=%s",
            (a_revs[2], a_revs[2]),
        )
        # (3) head + effective, but the lifecycle contradicts the status
        assert "contradicts the status" in refused(a_revs[2], "cancelled")
        _exec(
            admin,
            "UPDATE activities a JOIN activity_revisions r ON r.activity_id = a.id"
            " SET a.status='rejected' WHERE r.id=%s",
            (a_revs[2],),
        )
        assert "contradicts the status" in refused(a_revs[2], "active")
        _exec(
            admin,
            "UPDATE activities a JOIN activity_revisions r ON r.activity_id = a.id"
            " SET a.status='effective' WHERE r.id=%s",
            (a_revs[2],),
        )
        # the publisher never writes 'backfill' (no session; cannot open one)
        assert "needs a migrator session" in refused(a_revs[2], "active", "backfill")
        assert _errno(pconn, mal.SQL_SESSION_OPEN) == ER_TABLE
        # the consistent row is accepted
        _exec(pconn, INS, (a_revs[2], w.owner, "active", "publisher"))
        pconn.commit()
        # insert-only: no update grant, and the trigger refuses even admin
        assert _errno(pconn, f"UPDATE {SIDE} SET lifecycle='cancelled'") == ER_TABLE
        assert _errno(admin, f"UPDATE {SIDE} SET lifecycle='cancelled'") == ER_SIGNAL
        # an unpublished (legacy) revision never gets a lifecycle
        legacy = _legacy_revision(w)
        assert "only a published" in _rejected(
            admin, INS, (legacy, w.owner, "active", "publisher"), code=ER_SIGNAL
        )
    finally:
        pconn.close()


def _legacy_revision(w: World) -> str:
    """Insert a legacy-import revision (staged activity, ``generation_id`` NULL)."""
    admin = w.admin()
    aid, rid = _uid(), _uid()
    _exec(
        admin,
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date, status, effective_revision_id) VALUES"
        " (%s,%s,%s,'buy','2026-01-02','staged',%s)",
        (aid, w.owner, w.account, rid),
    )
    _exec(
        admin,
        "INSERT INTO activity_revisions (id, owner_id, activity_id, revision_no,"
        " valid_as_of, observed_at, original_type, currency, content_sha256)"
        " VALUES (%s,%s,%s,1,NOW(6),NOW(6),'BUY','USD',%s)",
        (rid, w.owner, aid, "0" * 64),
    )
    return rid


# ---- A17: hash-verified backfill at maximum precision, and the gate -----------------

MICRO = timedelta(microseconds=654321)


def _precision_rows(w: World, tag: int) -> list[ap.ActivityRevisionRow]:
    """Every amount column at its full DECIMAL scale and the awkward shapes."""
    v = al.val
    keys = [f"snaptrade:bind1:acct1:v{tag}p{i}" for i in range(4)]
    return [
        al.row(
            w,
            keys[0],
            amount="-1234567890123456.12345678",  # MONEY (24,8), full
            units=v("123456789012345678.123456789012"),  # UNITS (30,12), full
            price=v("12345678901234.0123456789"),  # PRICE (24,10), full
            fee=v("100"),  # zero scale
            commission=v("1.50000000"),  # trailing zeros
            accrued_interest=v("-0.00000001"),  # smallest negative MONEY
            fx_rate=v("123456789012.123456789012"),  # RATE (24,12), full
            valid_as_of=al.T0 + MICRO,
            trade_at=datetime(2026, 11, 30, 14, 30, 5, 123456, tzinfo=timezone.utc),
            time_precision="subsecond",
            settle_date=date(2026, 12, 2),
        ),
        al.row(
            w,
            keys[1],
            amount="-0.10",
            units=v("-5"),
            price=al.NULL,
            description=None,
            valid_as_of=al.T0 + timedelta(microseconds=1),
        ),
        al.row(
            w,
            keys[2],
            activity_class="dividend",
            amount="12.00000000",
            units=al.NULL,
            price=al.NULL,
            description="synthétique ✓ 'quoted' \"x\"",
            trade_at=datetime(2026, 11, 30, 9, 0, tzinfo=timezone(timedelta(hours=-5))),
            time_precision="minute",
        ),
        al.row(w, keys[3], amount="0.00000000", fee=v("-0")),
    ]


def test_backfill_proves_lifecycles_from_stored_values(world: World, monkeypatch):
    w = world
    n = len(mal.PINNED_PUBLISHER_VERSIONS)
    for tag, version in enumerate(mal.PINNED_PUBLISHER_VERSIONS):
        with monkeypatch.context() as mp:  # fixtures under every pinned version
            mp.setattr(ap, "PUBLISHER_VERSION", version)
            rows = _precision_rows(w, tag)
            al.publish(w, al.cand(w, rows, f"batch:{tag}"))
            cancel = al.fix(rows[0], lifecycle="cancelled")
            al.publish(w, al.cand(w, [cancel], f"batch:{tag}c"))
            back = al.fix(cancel, lifecycle="active", amount=al.val("-0.01"))
            al.publish(w, al.cand(w, [back], f"batch:{tag}r"))
    expected = {rid: lc for rid, (lc, _by) in lifecycles(w).items()}
    assert list(expected.values()).count("cancelled") == n
    assert len(expected) == 6 * n

    # revisions an old publisher wrote: no lifecycle row yet
    _forget(w, expected)
    assert lifecycles(w) == {}
    dry = _run_backfill(w, monkeypatch)
    assert dry[-1] == (
        f"backfill dry run (nothing written): accounts=1, revisions={6 * n},"
        f" active={5 * n}, cancelled={n}, lifecycle_unprovable=0"
    ), dry
    assert lifecycles(w) == {}
    _run_backfill(w, monkeypatch, "--apply", "--yes")
    got = lifecycles(w)
    assert {rid: lc for rid, (lc, _by) in got.items()} == expected
    assert {by for _lc, by in got.values()} == {"backfill"}
    again = _run_backfill(w, monkeypatch, "--apply", "--yes")
    assert "accounts=0, revisions=0" in again[-1], again

    # a tampered header makes its revision unprovable: it stays unrecorded
    tampered = revisions(w, "snaptrade:bind1:acct1:v0p1")[0]
    _forget(w, [tampered])
    _exec(
        w.admin(),
        "UPDATE activities a JOIN activity_revisions r ON r.activity_id = a.id"
        " SET a.settle_date='2026-12-25' WHERE r.id=%s",
        (tampered,),
    )
    out = _run_backfill(w, monkeypatch, "--apply", "--yes", code=1)
    assert "revisions=1, active=0, cancelled=0, lifecycle_unprovable=1" in out[0]
    assert out[1].startswith("lifecycle_unprovable: 1 revision(s) stay unrecorded")
    assert tampered not in lifecycles(w)
    _revision_update_refused(w, tampered)


def test_backfill_gate_is_the_calling_migrator_session_until_closed(world: World):
    w = world
    r = al.row(w)
    al.publish(w, al.cand(w, [r]))
    rid = revisions(w, al.KEY_A)[0]
    _forget(w, [rid])
    m1 = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
    m2 = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
    pconn = w.publisher()
    args = (rid, w.owner, "active", "backfill")
    try:
        m1.autocommit(False)
        m1.begin()
        _exec(m1, mal.SQL_SESSION_OPEN)  # connection 1's open session
        for other in (m2, pconn):  # never counts for another connection
            assert "migrator session" in _rejected(other, INS, args, code=ER_SIGNAL)
            other.rollback()
        _exec(m1, INS, args)  # its own session: the legitimate backfill write
        _exec(m1, mal.SQL_SESSION_CLOSE)
        m1.commit()
        assert lifecycles(w)[rid] == ("active", "backfill")
        assert _errno(m1, f"UPDATE {mal.SESSIONS_TABLE} SET closed_at=NULL") == (
            ER_SIGNAL
        )
        _revision_update_refused(w, rid)

        # owner closes the backfill (flag + revokes): refused for every connection
        _forget(w, [rid])
        _apply_revokes(w)
        _apply_revokes(w)  # re-running the text is a no-op (REVOKE IF EXISTS)
        assert _errno(m2, mal.SQL_SESSION_OPEN) == ER_TABLE
        assert _errno(m2, INS, args) == ER_TABLE
        admin = w.admin()
        admin.begin()
        _exec(admin, mal.SQL_SESSION_OPEN)
        assert "the backfill is closed" in _rejected(admin, INS, args, code=ER_SIGNAL)
        admin.rollback()
        for sql in (
            f"UPDATE {mal.CLOSED_TABLE} SET closed_at=NOW(6)",
            f"DELETE FROM {mal.CLOSED_TABLE}",
        ):
            assert _errno(admin, sql) == ER_SIGNAL, sql
        _revision_update_refused(w, rid)
        # the triggers still work for the publisher after the revoke
        al.publish(w, al.cand(w, [al.fix(r, amount=al.val("-2"))], "batch:2"))
        assert len(lifecycles(w)) == 1
    finally:
        for conn in (m1, m2, pconn):
            conn.close()


# ---- A25: equal published_at in the #1643 backfill ---------------------------------


def test_interval_backfill_keeps_same_instant_activities_generations(
    world: World, monkeypatch
):
    w = world
    admin = w.admin()
    hh = _household(admin, w.s.core_db, w.owner, "h-a25")
    acct = _account(admin, w.s.core_db, w.owner, hh, "A25 ...0025")
    t = datetime(2026, 1, 5, 12, 0, 0, 250000)
    gens = []
    for no, eff in ((1, None), (2, 1)):
        gid, rec = _uid(), _uid()
        _exec(
            admin,
            "INSERT INTO ingest_receipts (id, owner_id, candidate_sha256,"
            " source_kind, target, policy_epoch, record_counts, status,"
            " committed_at) VALUES (%s,%s,SHA2(%s,256),'csv_import','activities',"
            " 1,'{}','committed',%s)",
            (rec, w.owner, rec, t),
        )
        _exec(
            admin,
            "INSERT INTO canonical_generations (id, owner_id, account_id, resource,"
            " generation_no, snapshot_id, receipt_id, valid_as_of, published_at,"
            " superseded_at, effective_marker) VALUES"
            " (%s,%s,%s,'activities',%s,NULL,%s,%s,%s,%s,%s)",
            (gid, w.owner, acct, no, rec, t, t, t if eff is None else None, eff),
        )
        gens.append(gid)
    monkeypatch.setattr(
        mg, "MIGRATION", dataclasses.replace(mg.MIGRATION, database=w.s.core_db)
    )

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    lines: list[str] = []
    assert (
        mg.run(["--backfill", "--apply", "--yes"], connect=connect, out=lines.append)
        == 0
    )
    rows = _exec(
        admin,
        "SELECT generation_id, in_force_from, in_force_to FROM"
        " canonical_generation_intervals WHERE account_id=%s ORDER BY id",
        (acct,),
    ).fetchall()
    assert sorted(rows, key=lambda r: gens.index(r[0])) == [
        (gens[0], t, t),  # zero-length, kept for activities
        (gens[1], t, None),
    ]
    # D3 as the reader sees it: both generations are known at K = t, neither
    # just before; no surviving generation lacks an interval (u = 0)
    reader = w.reader_conn()
    try:
        known = (
            "SELECT COUNT(DISTINCT g.id) FROM canonical_generations g WHERE"
            " g.owner_id=%s AND g.account_id=%s AND g.resource='activities' AND"
            " EXISTS (SELECT 1 FROM canonical_generation_intervals i WHERE"
            " i.owner_id=g.owner_id AND i.generation_id=g.id AND i.in_force_from <= %s)"
        )
        assert _exec(reader, known, (w.owner, acct, t)).fetchone()[0] == 2
        assert (
            _exec(
                reader, known, (w.owner, acct, t - timedelta(microseconds=1))
            ).fetchone()[0]
            == 0
        )
        unplaced = (
            "SELECT COUNT(*) FROM canonical_generations g WHERE g.owner_id=%s AND"
            " g.account_id=%s AND NOT EXISTS (SELECT 1 FROM"
            " canonical_generation_intervals i WHERE i.generation_id=g.id)"
        )
        assert _exec(reader, unplaced, (w.owner, acct)).fetchone()[0] == 0
    finally:
        reader.close()


# ---- A16 (repository side): reader sees a missing lifecycle -------------------------


def test_reader_sees_unrecorded_revisions_and_erasure_times_only(world: World):
    w = world
    al.publish(w, al.cand(w, [al.row(w), al.row(w, al.KEY_B)]))
    gap = revisions(w, al.KEY_B)[0]
    _forget(w, [gap])
    reader = w.reader_conn()
    try:
        rows = _exec(
            reader,
            "SELECT r.id, l.lifecycle FROM activity_revisions r LEFT JOIN"
            f" {SIDE} l ON l.revision_id = r.id WHERE r.owner_id=%s"
            " AND r.generation_id IS NOT NULL",
            (w.owner,),
        ).fetchall()
        assert dict(rows) == {revisions(w, al.KEY_A)[0]: "active", gap: None}
        _exec(
            reader,
            "SELECT owner_id, erased_at FROM erasure_tombstones WHERE owner_id=%s",
            (w.owner,),
        ).fetchall()
        assert (
            _errno(reader, "SELECT erased_counts FROM erasure_tombstones") == ER_COLUMN
        )
        assert _errno(reader, INS, (gap, w.owner, "active", "publisher")) == ER_TABLE
    finally:
        reader.close()


# ---- erasure ------------------------------------------------------------------------


def _csv_activity(w: World) -> str:
    """Publish one CSV activity (its own lineage and source link)."""
    w.link(w.account, "csv_import")
    r = al.row(w, "csv_import:file1:row1")
    c = replace(al.cand(w, [r], "csv:1"), source_kind="csv_import")
    al.publish(w, c)
    return revisions(w, "csv_import:file1:row1")[0]


def test_erasure_deletes_snaptrade_lifecycles_and_keeps_csv_ones(world: World):
    w = world
    csv_rev = _csv_activity(w)
    # two SnapTrade activities
    al.publish(w, al.cand(w, [al.row(w)]))
    al.publish(w, al.cand(w, [al.row(w, al.KEY_B)], "batch:2"))
    assert len(lifecycles(w)) == 3
    control = control_for(w)
    store = _store(w)
    eraser = _connect(w.s.cfg, w.s.core_db, *store.user)
    try:
        # #1704: the eraser has no DELETE on the side table any more
        _rejected(
            eraser,
            f"DELETE FROM {SIDE} WHERE revision_id=%s",
            (csv_rev,),
            code=ER_TABLE,
        )
    finally:
        eraser.close()
    msg = _rejected(
        w.admin(),
        f"DELETE FROM {SIDE} WHERE revision_id=%s",
        (csv_rev,),
        code=ER_SIGNAL,
    )
    assert "only with its revision" in msg
    res = _erase(w, control, store)
    assert res["status"] == "erased", res
    assert lifecycles(w) == {csv_rev: ("active", "publisher")}
    assert w.count("activity_revisions") == 1


def test_erasure_repoints_over_skipped_revisions_that_have_lifecycles(world: World):
    """#1673 + #1683: erased (skipped) SnapTrade revisions carry lifecycle
    rows; the eraser deletes those rows before the revisions it skips, the
    re-point still succeeds and the erasure ends ``erased``.
    """
    w = world
    csv_rev = _csv_activity(w)
    snap_key = "snaptrade:bind1:acct1:chain"
    r1 = al.row(w, key=snap_key)
    al.publish(w, al.cand(w, [r1], "chain:1"))
    al.publish(w, al.cand(w, [al.fix(r1, amount=al.val("-1500.30"))], "chain:2"))
    gen = {
        rid: g
        for rid, g in _exec(
            w.admin(), "SELECT id, generation_id FROM activity_revisions"
        ).fetchall()
    }
    g_csv, g_snap = gen[csv_rev], gen[revisions(w, snap_key)[0]]
    # A: csv a1 <- snaptrade-only a2 <- csv a3 (effective); C: snaptrade-only
    # c1 <- csv c2 (effective): no predecessor survives
    a = _activity(w, "2026-11-02")
    a1 = _revision(w, a, 1, g_csv, None, "csv_import")
    a2 = _revision(w, a, 2, g_snap, a1, "snaptrade")
    a3 = _revision(w, a, 3, g_csv, a2, "csv_import")
    _effective(w, a, a3)
    c = _activity(w, "2026-11-03")
    c1 = _revision(w, c, 1, g_snap, None, "snaptrade")
    c2 = _revision(w, c, 2, g_csv, c1, "csv_import")
    _effective(w, c, c2)
    # their lifecycles, written as a backfill session would (synthetic rows)
    admin = w.admin()
    _exec(
        admin,
        f"INSERT INTO {mal.SESSIONS_TABLE} (connection_id) VALUES (CONNECTION_ID())",
    )
    for rid in (a1, a2, a3, c1, c2):
        _exec(admin, INS, (rid, w.owner, "active", "backfill"))
    _exec(
        admin,
        f"UPDATE {mal.SESSIONS_TABLE} SET closed_at=NOW(6)"
        " WHERE connection_id=CONNECTION_ID()",
    )
    assert len(lifecycles(w)) == 8
    res = _erase(w, control_for(w), _store(w))
    assert res["status"] == "erased", res
    assert set(lifecycles(w)) == {csv_rev, a1, a3, c2}
    links = dict(
        _exec(
            w.admin(), "SELECT id, supersedes_revision_id FROM activity_revisions"
        ).fetchall()
    )
    assert links == {csv_rev: None, a1: None, a3: a1, c2: None}


def test_backfill_proves_a_cancellation_whose_predecessor_was_erased(
    world: World, monkeypatch
):
    """#1673: an erasure may re-point a kept cancellation's
    ``supersedes_revision_id`` to NULL. The hash still proves ``cancelled``, and
    the trigger accepts that ``backfill`` row (a ``publisher`` row would still
    need the predecessor).
    """
    w = world
    al.publish(w, al.cand(w, [al.row(w)]))  # an activities generation
    gen = _exec(
        w.admin(),
        "SELECT id FROM canonical_generations WHERE account_id=%s"
        " AND resource='activities'",
        (w.account,),
    ).fetchone()[0]
    # the state after such a re-point, built directly (synthetic)
    cancelled = al.row(w, "snaptrade:bind1:acct1:repoint", lifecycle="cancelled")
    aid, rid = _uid(), _uid()
    admin = w.admin()
    _exec(
        admin,
        "INSERT INTO activities (id, owner_id, account_id, activity_class,"
        " trade_date, trade_at, time_precision, settle_date, instrument_id, status,"
        " effective_revision_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'rejected',%s)",
        (aid, w.owner, w.account, *cancelled.header(), rid),
    )
    amounts: list = []
    for name in ap.REVISION_AMOUNTS:
        a = getattr(cancelled, name)
        amounts += [a.value, a.state.value]
    cols = ", ".join(c for n in ap.REVISION_AMOUNTS for c in (n, f"{n}_state"))
    _exec(
        admin,
        "INSERT INTO activity_revisions (id, owner_id, activity_id, revision_no,"
        f" valid_as_of, observed_at, original_type, {cols}, currency, description,"
        " content_sha256, supersedes_revision_id, generation_id) VALUES"
        f" (%s,%s,%s,2,%s,NOW(6),%s,{', '.join(['%s'] * len(amounts))},%s,%s,%s,"
        " NULL,%s)",
        (
            rid,
            w.owner,
            aid,
            ap._db_ts(cancelled.valid_as_of),  # pylint: disable=protected-access
            cancelled.original_type,
            *amounts,
            cancelled.currency,
            cancelled.description,
            cancelled.content_sha256,
            gen,
        ),
    )
    pconn = w.publisher()
    try:
        msg = _rejected(
            pconn, INS, (rid, w.owner, "cancelled", "publisher"), code=ER_SIGNAL
        )
        assert "needs a predecessor" in msg
    finally:
        pconn.close()
    out = _run_backfill(w, monkeypatch, "--apply", "--yes")
    assert "revisions=1, active=0, cancelled=1, lifecycle_unprovable=0" in out[-1]
    assert lifecycles(w)[rid] == ("cancelled", "backfill")
