"""Opt-in live test: as-of history after rollbacks and erasure restores (#1643).

The reported scenario on MySQL 8.4, with every writer running as its own
restricted role (``pdp_publisher``, ``pdp_pointer_rollback``, ``pdp_eraser``)
and every read as ``pdp_reader``: g1 CSV, g2 CSV, g3 SnapTrade; owner
rollbacks and an erasure restore; more publishes; then as-of reads at an
instant inside every period. Also: the in-force interval table's triggers and
grants, and the backfill reproducing the writers' history from the rows.

Same gating as ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only,
never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-1643 -p 127.0.0.1:34070:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34070' pytest -m integration \
        tests/portfolio_db/test_generation_intervals_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals,too-many-statements
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import contextlib
import dataclasses
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from portfolio_utils.portfolio_db import migrate_generation_intervals as mg
from portfolio_utils.portfolio_db.publish import pointer_rollback as pr
from portfolio_utils.portfolio_db.read_api.repository import (
    PortfolioReadRepository,
    SqlSession,
)
from portfolio_utils.portfolio_db.read_api.service import ReadService

from . import test_snapshot_publisher_live as sl
from .test_ddl_live_smoke import (
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _rejected,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_erasure_live import _erase, _store
from .test_pointer_rollback_live import Env
from .test_publish_fence_live import control_for
from .test_snapshot_publisher_live import World, world

pytestmark = pytest.mark.integration

ER_SIGNAL, ER_TABLE, ER_COLUMN, ER_FK = 1644, 1142, 1143, 1451


def _errno(conn, sql: str, args=None) -> int:
    """Execute ``sql`` expecting a MySQL error; return its errno."""
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    with pytest.raises(pymysql.MySQLError) as info:
        _exec(conn, sql, args)
    return int(info.value.args[0])


def _gap() -> None:
    time.sleep(0.02)  # distinct microsecond instants between writes


def published_at(w: World, gid: str) -> datetime:
    return _exec(
        w.admin(),
        "SELECT published_at FROM canonical_generations WHERE id=%s",
        (gid,),
    ).fetchone()[0]


def decided_at(w: World, decision_id: str) -> datetime:
    return _exec(
        w.admin(),
        "SELECT decided_at FROM pointer_rollback_decisions WHERE id=%s",
        (decision_id,),
    ).fetchone()[0]


def mid(a: datetime, b: datetime) -> datetime:
    return a + (b - a) / 2


def as_of(w: World, when: datetime, account: str | None = None):
    """Return ``(generation id or None, erased flag)`` as the reader sees it."""
    conn = w.reader_conn()
    try:
        gen = SqlSession(conn.cursor()).generation(
            w.owner, account or w.account, "positions", when
        )
    finally:
        conn.close()
    if gen is None:
        return None, False
    return gen["id"], gen["erased_generation"]


def window_as_of(w: World, when: datetime):
    """Apply the pre-#1643 rule (highest number whose window covers ``when``).

    Evaluated on today's rows, it shows what the bug returned.
    """
    row = _exec(
        w.admin(),
        "SELECT id FROM canonical_generations WHERE owner_id=%s AND account_id=%s"
        " AND resource='positions' AND published_at <= %s"
        " AND (superseded_at IS NULL OR superseded_at > %s)"
        " ORDER BY generation_no DESC LIMIT 1",
        (w.owner, w.account, when, when),
    ).fetchone()
    return row[0] if row else None


def intervals(w: World, account: str | None = None) -> list[tuple]:
    return list(
        _exec(
            w.admin(),
            "SELECT generation_id, generation_no, in_force_from, in_force_to,"
            " opened_by FROM canonical_generation_intervals WHERE owner_id=%s"
            " AND account_id=%s AND resource='positions' ORDER BY id",
            (w.owner, account or w.account),
        ).fetchall()
    )


def rollback(e: Env, to: str, current: str) -> pr.RollbackResult:
    _gap()
    result = e.rollback(to, current)
    _gap()
    return result


def publish(e: Env, day: int, source: str, epoch: int = 1) -> str:
    _gap()
    if epoch == 1:
        r = e.publish(day, source=source)
    else:  # after a disconnect bumped the policy epoch
        r = e.w.publish(
            sl.cand(
                e.w,
                [sl.pos(e.w.inst[0], str(10 + day), "1000.00")],
                as_of=sl.T0 + timedelta(days=day),
                source_kind=source,
                epoch=epoch,
            )
        )
    _gap()
    assert r.generation_id, r
    return r.generation_id


def test_rollbacks_and_publishes_keep_as_of_history_exact(world: World):
    e = Env(world)
    w = e.w
    g1 = publish(e, 0, "csv_import")
    g2 = publish(e, 1, "csv_import")
    g3 = publish(e, 2, "snaptrade")
    e.connector("paused")  # PRD 21 steps 1-2 before the rollback
    d1 = rollback(e, g1, g3)
    g4 = publish(e, 3, "csv_import")
    # refused before #1643 (history_conflict): g1 was in force after g2's first
    # supersede; with the intervals the earlier periods stay exact
    d2 = rollback(e, g2, g4)
    g5 = publish(e, 4, "csv_import")

    t = [published_at(w, g) for g in (g1, g2, g3)]
    r1, t4, r2, t5 = (
        decided_at(w, d1.decision_id),
        published_at(w, g4),
        decided_at(w, d2.decision_id),
        published_at(w, g5),
    )
    expected = [
        (mid(t[0], t[1]), g1),
        (mid(t[1], t[2]), g2),
        (mid(t[2], r1), g3),
        (mid(r1, t4), g1),  # rolled back to g1
        (mid(t4, r2), g4),
        (mid(r2, t5), g2),  # rolled back to g2
        (t5.replace(year=t5.year + 1), g5),
    ]
    for when, gid in expected:
        assert as_of(w, when) == (gid, False), when
    # before the first publish: nothing was in force
    assert as_of(w, t[0].replace(year=t[0].year - 1)) == (None, False)
    # the old window rule answers g2 where g1 was in force (the reported bug)
    assert window_as_of(w, mid(r1, t4)) == g2
    # the writers' history: contiguous, one open interval, right openers
    hist = intervals(w)
    assert [h[0] for h in hist] == [g1, g2, g3, g1, g4, g2, g5]
    assert [h[4] for h in hist] == ["publish"] * 3 + [
        "rollback",
        "publish",
        "rollback",
        "publish",
    ]
    assert all(a[3] == b[2] for a, b in zip(hist, hist[1:]))
    assert [h[3] is None for h in hist].count(True) == 1

    # ---- read API envelope: the rolled-back generation, labelled --------------------
    svc = ReadService(PortfolioReadRepository(w.reader_conn, w.s.core_db))
    env = svc.read_resource(
        w.owner,
        w.account,
        "positions",
        as_of=mid(r1, t4).replace(tzinfo=timezone.utc),
    )
    assert env["meta"]["generation"]["id"] == g1
    assert env["meta"]["generation"]["rolled_back"] is True
    assert env["meta"]["generation"]["in_force_from"] is not None

    # ---- the table refuses rewrites, even by the admin --------------------------------
    admin = w.admin()
    closed_id = _exec(
        admin,
        "SELECT id FROM canonical_generation_intervals WHERE owner_id=%s"
        " AND in_force_to IS NOT NULL ORDER BY id LIMIT 1",
        (w.owner,),
    ).fetchone()[0]
    for sql in (
        "UPDATE canonical_generation_intervals SET in_force_to = NOW(6) WHERE id=%s",
        "UPDATE canonical_generation_intervals SET in_force_from = '2000-01-01'"
        " WHERE id=%s",
        "UPDATE canonical_generation_intervals SET generation_id = NULL WHERE id=%s",
        "DELETE FROM canonical_generation_intervals WHERE id=%s",
    ):
        assert _errno(admin, sql, (closed_id,)) == ER_SIGNAL, sql
    # a second open interval of the chain is refused by the unique open marker
    assert (
        _errno(
            admin,
            "INSERT INTO canonical_generation_intervals (owner_id, account_id,"
            " resource, generation_id, generation_no, in_force_from, opened_by)"
            " VALUES (%s,%s,'positions',%s,1,NOW(6),'publish')",
            (w.owner, w.account, g1),
        )
        == 1062
    )
    # the reader cannot write, the publisher cannot delete
    rconn = w.reader_conn()
    assert (
        _errno(
            rconn,
            "UPDATE canonical_generation_intervals SET in_force_to=NOW(6) WHERE id=%s",
            (closed_id,),
        )
        == ER_TABLE
    )
    rconn.close()
    pconn = w.publisher()
    assert (
        _errno(
            pconn,
            "DELETE FROM canonical_generation_intervals WHERE id=%s",
            (closed_id,),
        )
        == ER_TABLE
    )
    assert (
        _errno(
            pconn,
            "UPDATE canonical_generation_intervals SET generation_id=NULL WHERE id=%s",
            (closed_id,),
        )
        == ER_COLUMN
    )
    pconn.close()

    # ---- backfill: a copy of the chain without intervals gets the same history -----
    _backfill_reproduces(w, {g1, g2, g3, g4, g5})


def _copy_chain(w: World) -> tuple[str, dict[str, str]]:
    """Copy the account's positions chain (rows and rollback decisions) to a new
    account, as data written before the interval table existed.
    """
    admin = w.admin()
    hh = _household(admin, w.s.core_db, w.owner, "h-backfill")
    other = _account(admin, w.s.core_db, w.owner, hh, "Backfill ...0009")
    gens = _exec(
        admin,
        "SELECT id, generation_no, snapshot_id, receipt_id, valid_as_of,"
        " published_at, superseded_at, effective_marker FROM canonical_generations"
        " WHERE owner_id=%s AND account_id=%s AND resource='positions'"
        " ORDER BY generation_no",
        (w.owner, w.account),
    ).fetchall()
    ids: dict[str, str] = {}
    for gid, no, snap, rec, valid_at, pub, sup, eff in gens:
        ids[gid] = _uid()
        _exec(
            admin,
            "INSERT INTO canonical_generations (id, owner_id, account_id, resource,"
            " generation_no, snapshot_id, receipt_id, valid_as_of, published_at,"
            " superseded_at, effective_marker) VALUES"
            " (%s,%s,%s,'positions',%s,%s,%s,%s,%s,%s,%s)",
            (ids[gid], w.owner, other, no, snap, rec, valid_at, pub, sup, eff),
        )
    decisions = _exec(
        admin,
        "SELECT from_generation_id, from_generation_no, to_generation_id,"
        " to_generation_no, to_source_kind, to_prior_superseded_at, channel,"
        " reason, decided_at FROM pointer_rollback_decisions WHERE owner_id=%s"
        " AND account_id=%s",
        (w.owner, w.account),
    ).fetchall()
    for fid, fno, tid, tno, kind, prior, channel, reason, at in decisions:
        _exec(
            admin,
            "INSERT INTO pointer_rollback_decisions (id, owner_id, account_id,"
            " resource, from_generation_id, from_generation_no, to_generation_id,"
            " to_generation_no, to_source_kind, to_prior_superseded_at, decided_by,"
            " channel, reason, decision_sha256, decided_at) VALUES"
            " (%s,%s,%s,'positions',%s,%s,%s,%s,%s,%s,'owner',%s,%s,%s,%s)",
            (
                _uid(),
                w.owner,
                other,
                ids.get(fid, fid),
                fno,
                ids.get(tid, tid),
                tno,
                kind,
                prior,
                channel,
                reason,
                uuid.uuid4().hex * 2,
                at,
            ),
        )
    return other, ids


def _run_backfill(w: World, monkeypatch, *args: str) -> list[str]:
    monkeypatch.setattr(
        mg, "MIGRATION", dataclasses.replace(mg.MIGRATION, database=w.s.core_db)
    )

    def connect(_db: str):
        conn = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
        conn.autocommit(False)
        return conn

    lines: list[str] = []
    assert mg.run(["--backfill", *args], connect=connect, out=lines.append) == 0
    return lines


_MP = pytest.MonkeyPatch


def _backfill_copy(w: World, expected: int) -> list[tuple]:
    """Backfill a copy of the chain; return its intervals with the original ids."""
    other, ids = _copy_chain(w)
    assert intervals(w, other) == []
    mp = _MP()
    try:
        dry = _run_backfill(w, mp)
        assert "dry run" in dry[-1] and f"intervals={expected}" in dry[-1], dry
        assert intervals(w, other) == []
        _run_backfill(w, mp, "--apply", "--yes")
        again = _run_backfill(w, mp, "--apply", "--yes")
        assert "intervals=0" in again[-1], again  # idempotent: nothing new
    finally:
        mp.undo()
    back = {v: k for k, v in ids.items()}
    assert {o for *_x, o in intervals(w, other)} == {"backfill"}
    return [(back.get(g), n, a, b) for g, n, a, b, _o in intervals_by_start(w, other)]


def intervals_by_start(w: World, account: str) -> list[tuple]:
    return list(
        _exec(
            w.admin(),
            "SELECT generation_id, generation_no, in_force_from, in_force_to,"
            " opened_by FROM canonical_generation_intervals WHERE owner_id=%s"
            " AND account_id=%s AND resource='positions' ORDER BY in_force_from, id",
            (w.owner, account),
        ).fetchall()
    )


def _backfill_reproduces(w: World, gens: set[str]) -> None:
    filled = _backfill_copy(w, 7)
    written = [(g, n, a, b) for g, n, a, b, _o in intervals(w)]
    assert filled == written and {g for g, *_r in filled} == gens


def test_erasure_restore_keeps_history_and_answers_erased(world: World):
    e = Env(world)
    w = e.w
    control = control_for(w)
    g1 = publish(e, 0, "csv_import")
    g2 = publish(e, 1, "csv_import")
    d1 = rollback(e, g1, g2)  # no SnapTrade in the chain yet: no fence needed
    g3 = publish(e, 2, "snaptrade")
    assert e.effective_id() == g3
    store = _store(w)
    _gap()
    assert _erase(w, control, store)["status"] == "erased"
    _gap()
    # #1658: the erasure restored the generation in force before g3 (g1, the
    # owner's rollback), never the newest remaining one (g2)
    assert e.effective_id() == g1
    _backfill_reproduces_erasure(w, (g1, g2))
    epoch = int(
        _exec(
            w.admin(),
            "SELECT MAX(epoch) FROM policy_epochs WHERE owner_id=%s",
            (w.owner,),
        ).fetchone()[0]
    )
    g4 = publish(e, 3, "csv_import", epoch=epoch)

    t1, t2 = published_at(w, g1), published_at(w, g2)
    r1, t4 = decided_at(w, d1.decision_id), published_at(w, g4)
    hist = intervals(w)
    assert [(h[0], h[4]) for h in hist] == [
        (g1, "publish"),
        (g2, "publish"),
        (g1, "rollback"),
        (None, "publish"),  # g3, erased: bounds kept, id cleared
        (g1, "erasure_restore"),  # #1658: the rollback stays in force
        (g4, "publish"),
    ]
    t3, erased_at = hist[3][2], hist[3][3]
    assert hist[3][1] == 3  # the erased generation's number stays (no values)
    assert as_of(w, mid(t1, t2)) == (g1, False)
    assert as_of(w, mid(t2, r1)) == (g2, False)
    assert as_of(w, mid(r1, t3)) == (g1, False)
    # the reported #1643 bug (g2 restored reopened its window) needed the old
    # newest-remaining restore; since #1658 g1 is restored and g2 stays closed
    assert window_as_of(w, mid(r1, t3)) == g1
    assert as_of(w, mid(t3, erased_at)) == (None, True)  # erased
    assert as_of(w, mid(erased_at, t4)) == (g1, False)  # restored (#1658)
    assert as_of(w, t4.replace(year=t4.year + 1)) == (g4, False)

    svc = ReadService(PortfolioReadRepository(w.reader_conn, w.s.core_db))
    env = svc.read_resource(
        w.owner,
        w.account,
        "positions",
        as_of=mid(t3, erased_at).replace(tzinfo=timezone.utc),
    )
    assert env["cache_state"] == "miss" and env["data"] is None
    assert [x["code"] for x in env["warnings"]] == ["generation_erased"]

    # the eraser may clear only SnapTrade generations' ids; never a CSV one
    econn = _connect(w.s.cfg, w.s.core_db, *store.user)
    csv_row = _exec(
        w.admin(),
        "SELECT id FROM canonical_generation_intervals WHERE generation_id=%s"
        " ORDER BY id LIMIT 1",
        (g1,),
    ).fetchone()[0]
    assert (
        _errno(
            econn,
            "UPDATE canonical_generation_intervals SET generation_id=NULL"
            " WHERE owner_id=%s AND id=%s",
            (w.owner, csv_row),
        )
        == ER_SIGNAL
    )
    econn.close()


def test_erasure_walks_erased_predecessors_to_the_rollback_target(world: World):
    """#1658: two SnapTrade generations after an owner rollback, both erased.

    The restore walks back through both erased periods to g1 (the rollback
    target), never g2 (the newest remaining, which the owner rolled away
    from). Canary: neither erased generation's id survives anywhere in the
    interval history, and no read of any instant returns it.
    """
    e = Env(world)
    w = e.w
    control = control_for(w)
    g1 = publish(e, 0, "csv_import")
    g2 = publish(e, 1, "csv_import")
    d1 = rollback(e, g1, g2)
    g3 = publish(e, 2, "snaptrade")
    g4 = publish(e, 3, "snaptrade")
    assert e.effective_id() == g4
    _gap()
    assert _erase(w, control, _store(w))["status"] == "erased"
    assert e.effective_id() == g1
    hist = intervals(w)
    assert [(h[0], h[4]) for h in hist] == [
        (g1, "publish"),
        (g2, "publish"),
        (g1, "rollback"),
        (None, "publish"),
        (None, "publish"),
        (g1, "erasure_restore"),
    ]
    assert not {g3, g4} & {h[0] for h in hist}
    r1 = decided_at(w, d1.decision_id)
    instants = [h[2] for h in hist] + [r1, hist[-1][2].replace(year=2100)]
    for when in instants:
        gid, _erased = as_of(w, when)
        assert gid not in (g3, g4), when
    # the label stays "rolled back": the owner's rollback is what is in force
    svc = ReadService(PortfolioReadRepository(w.reader_conn, w.s.core_db))
    env = svc.read_resource(w.owner, w.account, "positions")
    assert "rolled_back" in [x["code"] for x in env["warnings"]]
    assert g3 not in repr(env) and g4 not in repr(env)


def test_erasure_without_its_predecessor_restores_the_newest_remaining(
    world: World, monkeypatch
):
    """#1775: the erased generation's predecessor is gone, so the restore
    falls back to the newest remaining generation.

    g1, g2 CSV and the owner's rollback to g1 ran on pre-#1643 code (no
    interval; backfill not applied), then g3 SnapTrade opened the chain's
    first interval. Erasing g3 finds no predecessor interval (the triggers
    refuse deleting a CSV generation row, so this is how one goes missing
    live) and restores g2, the newest remaining, which clears its
    ``superseded_at``: the pre-#1643 window rule answers g2 inside the
    rollback period again. The as-of read never does (the #1643 behaviour
    on the fallback path); it answers "erased" for g3's period and g2 after.
    """
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        intervals as iv,
    )

    e = Env(world)
    w = e.w
    control = control_for(w)
    with monkeypatch.context() as old_code:
        old_code.setattr(iv, "move", lambda _cur, _chain, at, *_a, **_k: at)
        g1 = publish(e, 0, "csv_import")
        g2 = publish(e, 1, "csv_import")
        d1 = rollback(e, g1, g2)
    assert intervals(w) == []
    g3 = publish(e, 2, "snaptrade")
    assert e.effective_id() == g3
    _gap()
    assert _erase(w, control, _store(w))["status"] == "erased"
    assert e.effective_id() == g2  # the newest remaining, not g1
    hist = intervals(w)
    assert [(h[0], h[4]) for h in hist] == [
        (None, "publish"),  # g3, erased: bounds kept, id cleared
        (g2, "erasure_restore"),  # the fallback
    ]
    r1 = decided_at(w, d1.decision_id)
    t3, erased_at = hist[0][2], hist[0][3]
    assert hist[1][2] == erased_at
    # g2's reopened window covers the rollback period (the #1643 bug); the
    # interval read has no generation in force there, and never g2
    assert window_as_of(w, mid(r1, t3)) == g2
    assert as_of(w, mid(r1, t3)) == (None, False)
    assert as_of(w, mid(t3, erased_at)) == (None, True)  # erased
    assert as_of(w, erased_at.replace(year=erased_at.year + 1)) == (g2, False)
    for when in (published_at(w, g1), r1, t3, erased_at):
        assert as_of(w, when)[0] != g3, when


def _backfill_reproduces_erasure(w: World, gens: tuple[str, str]) -> None:
    """#1643 review: the backfill over the rows of an erased successor.

    #1658: the restore put back g1, the generation in force before the erased
    one, and cleared its ``superseded_at``, so the rows no longer show the
    erased period. The backfill (for chains with no interval yet, i.e. data
    from before #1643, whose erasures restored the newest remaining
    generation) attributes it to the generation in force before, its
    documented approximation. Erased content never comes back: the erased
    generation is in neither history.
    """
    g1, g2 = gens
    written = [(g, n, a, b) for g, n, a, b, _o in intervals(w)]
    filled = _backfill_copy(w, 3)
    assert [g for g, *_r in written] == [g1, g2, g1, None, g1]
    assert [g for g, *_r in filled] == [g1, g2, g1]
    assert filled[:2] == written[:2]
    assert filled[2][:3] == written[2][:3] and filled[2][3] is None


# ---- review fixes (#1643): INSERT guard, rollout order, revoke, fail closed --------


def _scratch_chain(w: World, slug: str) -> str:
    admin = w.admin()
    hh = _household(admin, w.s.core_db, w.owner, f"h-{slug}")
    return _account(admin, w.s.core_db, w.owner, hh, f"Scratch {slug} ...0001")


_INS = (
    "INSERT INTO canonical_generation_intervals (owner_id, account_id, resource,"
    " generation_id, generation_no, in_force_from, in_force_to, opened_by)"
    " VALUES (%s,%s,'positions',NULL,NULL,%s,%s,%s)"
)


@contextlib.contextmanager
def _backfill_session(conn):
    """Open a backfill session on ``conn`` as the backfill does: insert, write,
    close and commit in one transaction (the session is never seen open).
    """
    conn.begin()
    try:
        _exec(conn, mg.SQL_SESSION_OPEN)
        yield
        _exec(conn, mg.SQL_SESSION_CLOSE)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def test_insert_trigger_accepts_writers_and_backfill_and_refuses_the_rest(
    world: World,
):
    w = world
    admin = w.admin()
    acct = _scratch_chain(w, "ins")
    t = [datetime(2026, 12, d) for d in range(1, 8)]

    def ins(start, end, by):
        _exec(admin, _INS, (w.owner, acct, start, end, by))

    def refused(start, end, by) -> int:
        return _errno(admin, _INS, (w.owner, acct, start, end, by))

    # empty chain: a writer opens an open interval; a closed one is refused
    assert refused(t[2], t[3], "publish") == ER_SIGNAL
    ins(t[2], None, "publish")
    # a writer never starts before the chain's latest bound
    assert refused(t[1], None, "rollback") == ER_SIGNAL
    _exec(
        admin,
        "UPDATE canonical_generation_intervals SET in_force_to=%s WHERE owner_id=%s"
        " AND account_id=%s AND in_force_to IS NULL",
        (t[4], w.owner, acct),
    )
    assert refused(t[3], None, "publish") == ER_SIGNAL  # before the closed end
    ins(t[4], None, "erasure_restore")  # exactly at the latest bound
    # backfill: never without an open session of this connection (even admin)
    assert refused(t[1], t[2], "backfill") == ER_SIGNAL
    with _backfill_session(admin):
        # only before the chain's earliest interval, never open
        assert refused(t[0], None, "backfill") == ER_SIGNAL
        assert refused(t[0], t[3], "backfill") == ER_SIGNAL  # overlaps t[2]..
        ins(t[1], t[2], "backfill")  # ends at the earliest start
        ins(t[0], t[1], "backfill")
        assert refused(t[5], t[6], "backfill") == ER_SIGNAL  # after the history
        # backfill on an empty chain may leave the last interval open
        empty = _scratch_chain(w, "ins2")
        _exec(admin, _INS, (w.owner, empty, t[0], None, "backfill"))
    assert [(r[2], r[3], r[4]) for r in intervals_by_start(w, acct)] == [
        (t[0], t[1], "backfill"),
        (t[1], t[2], "backfill"),
        (t[2], t[4], "publish"),
        (t[4], None, "erasure_restore"),
    ]


def _apply_revokes(w: World) -> None:
    lines: list[str] = []
    assert mg.run(["--emit-revokes"], out=lines.append) == 0
    admin = w.admin()
    for stmt in _scoped("\n".join(lines), w.s.tag, "openbb_portfolio", w.s.core_db):
        _exec(admin, stmt)


def test_backfill_after_new_code_publishes_then_revoke(world: World, monkeypatch):
    """Rollout order: old code moves pointers (no intervals), the new code is
    deployed and publishes and rolls back, then the backfill fills only the
    history before each chain's first interval; the post-backfill revoke
    leaves every writer working and stops any later backfill.
    """
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        intervals as iv,
    )

    e = Env(world)
    w = e.w
    control = control_for(w)
    with monkeypatch.context() as old_code:  # code that ignores the table
        old_code.setattr(iv, "move", lambda _cur, _chain, at, *_a, **_k: at)
        g1 = publish(e, 0, "csv_import")
        g2 = publish(e, 1, "csv_import")
        d1 = rollback(e, g1, g2)
        g3 = publish(e, 2, "csv_import")
    assert intervals(w) == []
    g4 = publish(e, 3, "csv_import")  # new code from here on
    d2 = rollback(e, g2, g4)
    assert [(h[0], h[4]) for h in intervals(w)] == [(g4, "publish"), (g2, "rollback")]

    t1, t2, t3, t4 = (published_at(w, g) for g in (g1, g2, g3, g4))
    r1, r2 = decided_at(w, d1.decision_id), decided_at(w, d2.decision_id)
    dry = _run_backfill(w, monkeypatch)
    assert "intervals=4" in dry[-1], dry
    _run_backfill(w, monkeypatch, "--apply", "--yes")
    hist = intervals_by_start(w, w.account)
    assert [(h[0], h[2], h[3], h[4]) for h in hist] == [
        (g1, t1, t2, "backfill"),
        (g2, t2, r1, "backfill"),
        (g1, r1, t3, "backfill"),
        (g3, t3, t4, "backfill"),  # ends at the new code's first interval
        (g4, t4, r2, "publish"),
        (g2, r2, None, "rollback"),
    ]
    for when, gid in (
        (mid(t1, t2), g1),
        (mid(t2, r1), g2),
        (mid(r1, t3), g1),
        (mid(t3, t4), g3),
        (mid(t4, r2), g4),
        (r2.replace(year=r2.year + 1), g2),
    ):
        assert as_of(w, when) == (gid, False), when
    again = _run_backfill(w, monkeypatch, "--apply", "--yes")
    assert "intervals=0" in again[-1], again

    # ---- required post-backfill revoke (owner) -------------------------------------
    _apply_revokes(w)
    before = w.count("canonical_generation_intervals")
    monkeypatch.setattr(
        mg, "MIGRATION", dataclasses.replace(mg.MIGRATION, database=w.s.core_db)
    )
    migrator = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
    assert (
        _errno(
            migrator,
            "INSERT INTO canonical_generation_intervals (owner_id, account_id,"
            " resource, in_force_from, in_force_to, opened_by)"
            " VALUES (%s,%s,'positions','2000-01-01','2000-01-02','backfill')",
            (w.owner, w.account),
        )
        == ER_TABLE
    )
    assert _errno(migrator, "SELECT published_at FROM canonical_generations") in (
        ER_TABLE,
        ER_COLUMN,
    )
    migrator.close()
    # every writer still works: the triggers read what the revoke kept
    g5 = publish(e, 4, "csv_import")
    d3 = rollback(e, g4, g5)
    assert w.count("canonical_generation_intervals") == before + 2
    assert as_of(w, decided_at(w, d3.decision_id).replace(year=2100)) == (g4, False)
    # ... and so does an erasure restore (flag set, migrator revoked)
    g6 = publish(e, 5, "snaptrade")
    _gap()
    assert _erase(w, control, _store(w))["status"] == "erased"
    # #1658: g4, in force before g6 (the owner rolled g5 back), not g5
    assert e.effective_id() == g4
    tail = [(h[0], h[4]) for h in intervals_by_start(w, w.account)][-2:]
    assert tail == [(None, "publish"), (g4, "erasure_restore")]  # g6 erased
    assert g6 not in {h[0] for h in intervals(w)}


def test_publisher_without_interval_grant_or_table_fails_closed(world: World):
    e = Env(world)
    w = e.w
    publish(e, 0, "csv_import")
    admin = w.admin()

    def state():
        return (
            tuple(
                w.count(t)
                for t in (
                    "canonical_generations",
                    "ingest_receipts",
                    "account_snapshots",
                    "canonical_generation_intervals",
                )
            ),
            e.effective_id(),
        )

    before = state()
    _exec(
        admin,
        f"REVOKE INSERT ON `{w.s.core_db}`.canonical_generation_intervals FROM '{w.s.tag}_pdp_publisher'",
    )
    with pytest.raises(sl.sp.PublishFailed, match="errno=1142"):
        e.publish(1, source="csv_import")
    assert state() == before
    _exec(admin, "DROP TABLE canonical_generation_intervals")
    with pytest.raises(sl.sp.PublishFailed, match="errno=1146"):
        e.publish(2, source="csv_import")
    assert (
        tuple(
            w.count(t)
            for t in ("canonical_generations", "ingest_receipts", "account_snapshots")
        )
        == before[0][:3]
    )
    assert e.effective_id() == before[1]


def test_erasure_takes_the_chain_head_before_any_interval_lock(world: World):
    """#1643 review: a publisher holding the chain head blocks the erasure
    before it locks any interval row (same order as the publishers).
    """
    import threading  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    e = Env(world)
    w = e.w
    control = control_for(w)
    publish(e, 0, "csv_import")
    publish(e, 1, "snaptrade")
    store = _store(w)
    holder = w.publisher()
    _exec(holder, "SET SESSION innodb_lock_wait_timeout = 30")
    holder.begin()
    _exec(holder, sl.sp.SQL_LOCK_CHAIN, (w.owner, w.account, "positions"))
    result: dict = {}

    def run():
        try:
            result["out"] = _erase(w, control, store)
        except BaseException as exc:  # pylint: disable=broad-except
            result["err"] = exc

    th = threading.Thread(target=run)
    th.start()
    admin = w.admin()
    waiting = None
    try:
        for _ in range(300):
            waiting = _exec(
                admin,
                "SELECT w.REQUESTING_ENGINE_TRANSACTION_ID, l.OBJECT_NAME"
                " FROM performance_schema.data_lock_waits w"
                " JOIN performance_schema.data_locks l"
                " ON l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
                " WHERE l.OBJECT_SCHEMA = %s",
                (w.s.core_db,),
            ).fetchone()
            if waiting or not th.is_alive():
                break
            time.sleep(0.05)
        assert waiting is not None, result
        trx, table = waiting
        assert table == "canonical_generations"
        held = _exec(
            admin,
            "SELECT COUNT(*) FROM performance_schema.data_locks"
            " WHERE ENGINE_TRANSACTION_ID = %s AND OBJECT_SCHEMA = %s"
            " AND OBJECT_NAME = 'canonical_generation_intervals'",
            (trx, w.s.core_db),
        ).fetchone()[0]
        assert held == 0  # no interval lock while waiting for the head
    finally:
        holder.rollback()
        holder.close()
        th.join(60)
    assert result.get("out", {}).get("status") == "erased", result


def test_activities_checkpoints_write_their_intervals(world: World):
    """#1643 review: each activities publish closes and opens the chain's interval."""
    from . import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        test_activity_publisher_live as al,
    )

    w = world
    first = al.publish(w, al.cand(w, [al.row(w, key="snaptrade:b:a:k1")], ref="b:1"))
    _gap()
    second = al.publish(w, al.cand(w, [al.row(w, key="snaptrade:b:a:k2")], ref="b:2"))
    rows = _exec(
        w.admin(),
        "SELECT generation_id, generation_no, in_force_from, in_force_to, opened_by"
        " FROM canonical_generation_intervals WHERE owner_id=%s AND account_id=%s"
        " AND resource='activities' ORDER BY id",
        (w.owner, w.account),
    ).fetchall()
    t1, t2 = (published_at(w, r.generation_id) for r in (first, second))
    assert [tuple(r) for r in rows] == [
        (first.generation_id, first.generation_no, t1, t2, "publish"),
        (second.generation_id, second.generation_no, t2, None, "publish"),
    ]


# ---- review round 2 (#1643): chain-checked generation, backfill gate ----------------


def test_generation_of_another_chain_is_refused_for_every_opener(world: World):
    """The FK checks the owner only; the INSERT trigger checks the chain."""
    e = Env(world)
    w = e.w
    g1 = publish(e, 0, "csv_import")
    no = _exec(
        w.admin(), "SELECT generation_no FROM canonical_generations WHERE id=%s", (g1,)
    ).fetchone()[0]
    other = _scratch_chain(w, "xchain")  # same owner, another account
    when = datetime(2030, 1, 1)
    sql = (
        "INSERT INTO canonical_generation_intervals (owner_id, account_id, resource,"
        " generation_id, generation_no, in_force_from, in_force_to, opened_by)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
    )
    cases = [
        (other, "positions", g1, no),  # another account's generation
        (w.account, "balances", g1, no),  # another resource's generation
        (w.account, "positions", g1, no + 1),  # right chain, wrong number
    ]
    pconn, rconn = w.publisher(), e.conn()
    try:
        for account, resource, gid, gno in cases:
            for conn, by in ((pconn, "publish"), (rconn, "rollback")):
                args = (w.owner, account, resource, gid, gno, when, None, by)
                assert _errno(conn, sql, args) == ER_SIGNAL, (account, resource, by)
                conn.rollback()
    finally:
        pconn.close()
        rconn.close()
    migrator = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
    try:
        with _backfill_session(migrator):
            for account, resource, gid, gno in cases[:2]:
                args = (w.owner, account, resource, gid, gno, when, None, "backfill")
                assert _errno(migrator, sql, args) == ER_SIGNAL, (account, resource)
            # the same generation on its own chain is accepted (before history)
            first = intervals_by_start(w, w.account)[0][2]
            _exec(
                migrator,
                sql,
                (
                    w.owner,
                    w.account,
                    "positions",
                    g1,
                    no,
                    first - timedelta(days=1),
                    first,
                    "backfill",
                ),
            )
    finally:
        migrator.close()
    assert intervals(w, other) == []
    assert [h[4] for h in intervals_by_start(w, w.account)] == ["backfill", "publish"]


def test_backfill_label_is_migrator_only_and_closed_for_good(world: World):
    """Only a session the migrator opened may write ``backfill``; once the owner
    sets the closed flag nobody may, before and after the revoke.
    """
    w = world
    t0, t1 = datetime(2001, 1, 1), datetime(2001, 1, 2)
    acct = _scratch_chain(w, "gate")
    pconn = w.publisher()
    migrator = _connect(w.s.cfg, w.s.core_db, *w.s.migrator)
    admin = w.admin()

    def publisher_backfill() -> int:
        code = _errno(pconn, _INS, (w.owner, acct, t0, t1, "backfill"))
        pconn.rollback()
        return code

    try:
        # before the flag: the publisher has no session and cannot open one
        assert publisher_backfill() == ER_SIGNAL
        assert _errno(pconn, mg.SQL_SESSION_OPEN) == ER_TABLE
        pconn.rollback()
        assert (
            _errno(pconn, f"INSERT INTO {mg.CLOSED_TABLE} (id) VALUES (1)") == ER_TABLE
        )
        pconn.rollback()
        # another connection's open session does not count
        migrator.begin()
        _exec(migrator, mg.SQL_SESSION_OPEN)
        assert publisher_backfill() == ER_SIGNAL
        migrator.rollback()
        # the migrator's own session: the legitimate backfill works
        with _backfill_session(migrator):
            _exec(migrator, _INS, (w.owner, acct, t0, t1, "backfill"))
        # a closed session never reopens
        assert (
            _errno(migrator, f"UPDATE {mg.SESSIONS_TABLE} SET closed_at = NULL")
            == ER_SIGNAL
        )

        # owner sets the flag only (revoke not yet applied)
        _exec(admin, f"INSERT IGNORE INTO {mg.CLOSED_TABLE} (id) VALUES (1)")
        assert publisher_backfill() == ER_SIGNAL
        migrator.begin()
        _exec(migrator, mg.SQL_SESSION_OPEN)  # still granted, but closed for good
        assert (
            _errno(
                migrator, _INS, (w.owner, acct, t0 - timedelta(days=9), t0, "backfill")
            )
            == ER_SIGNAL
        )
        migrator.rollback()
        for sql in (
            f"UPDATE {mg.CLOSED_TABLE} SET closed_at = NOW(6)",
            f"DELETE FROM {mg.CLOSED_TABLE}",
        ):
            assert _errno(admin, sql) == ER_SIGNAL, sql

        # the full post-backfill text (flag again: a no-op, then the revokes)
        _apply_revokes(w)
        assert publisher_backfill() == ER_SIGNAL
        assert _errno(migrator, mg.SQL_SESSION_OPEN) == ER_TABLE
    finally:
        pconn.close()
        migrator.close()
    assert [r[4] for r in intervals_by_start(w, acct)] == ["backfill"]


# ---- #1734: the pre-#1643 erasure flag p after a backfill-only history -----------


def _p_flag(w: World) -> int:
    """Return the read API's pre-#1643 erasure flag ``p`` for the owner."""
    conn = w.reader_conn()
    try:
        horizon = SqlSession(conn.cursor()).activity_horizon(
            w.owner, w.account, datetime(2100, 1, 1)
        )
    finally:
        conn.close()
    return int(horizon["erased_before"])


def _old_code_then_backfill(
    w: World, monkeypatch, erase_before: bool
) -> tuple[Env, str]:
    """Publish g1 CSV and g2 SnapTrade with code that ignores the interval table
    (optionally erasing there too: a genuine pre-#1643 erasure), then backfill.
    """
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        intervals as iv,
    )

    e = Env(w)
    with monkeypatch.context() as old_code:
        old_code.setattr(iv, "move", lambda _cur, _chain, at, *_a, **_k: at)
        g1 = publish(e, 0, "csv_import")
        publish(e, 1, "snaptrade")
        if erase_before:
            assert _erase(w, control_for(w), _store(w))["status"] == "erased"
            _gap()
    assert intervals(w) == []
    _run_backfill(w, monkeypatch, "--apply", "--yes")
    assert {h[4] for h in intervals(w)} == {"backfill"}
    return e, g1


def test_post_1643_erasure_after_backfill_only_history_clears_p(
    world: World, monkeypatch
):
    """#1734: the owner's only intervals are backfill rows; an erasure by the
    new code restores g1 at the tombstone instant, so ``p`` stays 0.
    """
    w = world
    e, g1 = _old_code_then_backfill(w, monkeypatch, erase_before=False)
    assert _p_flag(w) == 0  # no tombstone yet
    _gap()
    assert _erase(w, control_for(w), _store(w))["status"] == "erased"
    (tomb,) = _exec(
        w.admin(),
        "SELECT erased_at FROM erasure_tombstones WHERE owner_id=%s",
        (w.owner,),
    ).fetchone()
    tail = [(h[2], h[4]) for h in intervals_by_start(w, w.account)][-1]
    assert tail == (tomb, "erasure_restore")  # the restore opens at erased_at
    assert e.effective_id() == g1  # restored
    assert _p_flag(w) == 0


def test_genuine_pre_1643_erasure_still_sets_p(world: World, monkeypatch):
    """#1734 guard: an erasure before any interval was written keeps ``p = 1``."""
    w = world
    _old_code_then_backfill(w, monkeypatch, erase_before=True)
    assert _p_flag(w) == 1


def test_history_query_as_reader_excludes_the_rolled_away_generation(world: World):
    """#1659: the widgets' interval query runs as ``pdp_reader`` (no new grant)
    and, on the writers' real rows, names exactly the generation the owner
    rolled back from; a generation put back in force later is kept.
    """
    canonical = pytest.importorskip("openbb_portfolio.canonical")
    e = Env(world)
    w = e.w
    g1 = publish(e, 0, "csv_import")
    g2 = publish(e, 1, "csv_import")
    rollback(e, g1, g2)

    def away() -> set[str]:
        conn = w.reader_conn()
        try:
            cur = conn.cursor()
            cur.execute(canonical._INTERVALS_SQL, (w.owner,))
            return canonical.rolled_away(list(cur.fetchall()))
        finally:
            conn.close()

    assert away() == {g2}
    g3 = publish(e, 2, "csv_import")
    rollback(e, g2, g3)  # g2 back in force; g3 rolled away from
    assert away() == {g3}
