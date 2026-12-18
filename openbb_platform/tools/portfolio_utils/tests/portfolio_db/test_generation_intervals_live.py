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


def _backfill_reproduces(w: World, gens: set[str]) -> None:
    other, ids = _copy_chain(w)
    assert intervals(w, other) == []
    mp = _MP()
    try:
        dry = _run_backfill(w, mp)
        assert "dry run" in dry[-1] and "intervals=7" in dry[-1], dry
        assert intervals(w, other) == []
        _run_backfill(w, mp, "--apply", "--yes")
        again = _run_backfill(w, mp, "--apply", "--yes")
        assert "intervals=0" in again[-1], again  # idempotent: nothing new
    finally:
        mp.undo()
    back = {v: k for k, v in ids.items()}
    written = [(g, n, a, b) for g, n, a, b, _o in intervals(w)]
    filled = [(back[g], n, a, b) for g, n, a, b, o in intervals(w, other)]
    assert {o for *_x, o in intervals(w, other)} == {"backfill"}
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
    # the erasure restored the newest remaining generation, g2
    assert e.effective_id() == g2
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
        (g2, "erasure_restore"),
        (g4, "publish"),
    ]
    t3, erased_at = hist[3][2], hist[3][3]
    assert hist[3][1] == 3  # the erased generation's number stays (no values)
    assert as_of(w, mid(t1, t2)) == (g1, False)
    assert as_of(w, mid(t2, r1)) == (g2, False)
    assert as_of(w, mid(r1, t3)) == (g1, False)
    assert window_as_of(w, mid(r1, t3)) == g2  # the reported bug
    assert as_of(w, mid(t3, erased_at)) == (None, True)  # erased
    assert as_of(w, mid(erased_at, t4)) == (g2, False)  # restored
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
