"""Opt-in live test: owner-approved pointer rollback on MySQL 8.4 (#1640).

Runs core, facts, publication, erasure, compat and connector guards (the FS-028
``world`` fixture), then ``migrate_pointer_rollback`` as ``pdp_migrator`` with its
emitted grants, and works only as users holding the restricted roles: the
rollback as ``pdp_pointer_rollback``, publications as ``pdp_publisher``, reads as
``pdp_reader``. Gated and guarded like ``test_ddl_live_smoke.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306, scratch schemas and
users dropped afterwards)::

    docker run -d --rm --name pdp-1640 -p 127.0.0.1:34066:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34066' pytest -m integration \
        tests/portfolio_db/test_pointer_rollback_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals,too-many-statements
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import uuid
from datetime import timedelta

import pymysql
import pytest
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.portfolio_db import migrate_pointer_rollback as mr
from portfolio_utils.portfolio_db.publish import (
    pointer_rollback as pr,
    snapshots as sp,
)
from portfolio_utils.portfolio_db.read_api.repository import SqlSession

from .test_ddl_live_smoke import (
    _account,
    _connect,
    _exec,
    _household,
    _offline,
    _rejected,
    _run_portfolio,
    _scoped,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import (
    T0,
    World,
    cand,
    pos,
    world,
)

pytestmark = pytest.mark.integration

ER_SIGNAL, ER_TABLE, ER_COLUMN, ER_LOCK_WAIT = 1644, 1142, 1143, 1205
REASON = "synthetic: disputed SnapTrade batch, back to the CSV generation"


class Env:
    def __init__(self, w: World) -> None:
        self.w = w
        self.grants("roles")
        for _ in range(2):  # the second run is a recorded no-op
            assert _run_portfolio(w.s, mr.MIGRATION) == 0
        self.grants("tables")
        self.user = _user_for(w.admin(), w.s.cfg, w.s.tag, "pointer_rollback")
        w.s.users.append(self.user[0])

    def grants(self, phase: str) -> None:
        lines: list[str] = []
        assert mr.run([f"--emit-grants={phase}"], out=lines.append) == 0
        text = "\n".join(lines)
        for stmt in _scoped(text, self.w.s.tag, "openbb_portfolio", self.w.s.core_db):
            _exec(self.w.admin(), stmt)

    def conn(self, lock_wait: int | None = None):
        c = _connect(self.w.s.cfg, self.w.s.core_db, *self.user)
        c.autocommit(False)
        if lock_wait is not None:
            _exec(c, f"SET SESSION innodb_lock_wait_timeout = {int(lock_wait)}")
        return c

    def rollback(self, to, current, apply=True, lock_wait=None, **kw):
        conn = self.conn(lock_wait)
        try:
            return pr.rollback_pointer(
                conn,
                pr.RollbackRequest(
                    owner_id=kw.pop("owner", self.w.owner),
                    account_id=kw.pop("account", self.w.account),
                    resource=kw.pop("resource", "positions"),
                    to_generation_id=to,
                    expected_current_generation_id=current,
                    reason=REASON,
                    **kw,
                ),
                apply=apply,
                database=self.w.s.core_db,
            )
        finally:
            conn.close()

    def refused(self, to, current, **kw) -> str:
        before = self.state()
        with pytest.raises(pr.RollbackRefused) as info:
            self.rollback(to, current, **kw)
        assert self.state() == before
        return info.value.code

    def state(self):
        return (
            _exec(
                self.w.admin(),
                "SELECT id, effective_marker, superseded_at FROM canonical_generations"
                " WHERE owner_id=%s ORDER BY id",
                (self.w.owner,),
            ).fetchall(),
            self.w.count(mr.TABLE),
        )

    def effective_id(self) -> str:
        (row,) = self.w.effective()
        return row[0]

    def connector(self, state: str) -> None:
        _exec(
            self.w.admin(),
            "UPDATE connector_bindings SET state=%s WHERE id=%s",
            (state, self.w.binding),
        )

    def exclude_link(self) -> None:
        _exec(
            self.w.admin(),
            "UPDATE account_source_links SET link_state='excluded', active_marker=NULL,"
            " effective_to=NOW(6) WHERE owner_id=%s AND account_id=%s"
            " AND source_kind='snaptrade'",
            (self.w.owner, self.w.account),
        )

    def superseded_at(self, gid: str):
        return _exec(
            self.w.admin(),
            "SELECT superseded_at FROM canonical_generations WHERE id=%s",
            (gid,),
        ).fetchone()[0]

    def as_of(self, when) -> str:
        rconn = self.w.reader_conn()
        try:
            gen = SqlSession(rconn.cursor()).generation(
                self.w.owner, self.w.account, "positions", when
            )
        finally:
            rconn.close()
        return gen["id"]

    def publish(self, day: int, source="snaptrade", units="10"):
        c = cand(
            self.w,
            [pos(self.w.inst[0], units, "1000.00")],
            as_of=T0 + timedelta(days=day),
            source_kind=source,
        )
        return self.w.publish(c)


def test_rollback_fences_readers_and_resume(world: World):
    e = Env(world)
    w = e.w

    # ---- chain: CSV generation 1, SnapTrade generation 2 (effective) ------------
    g1 = e.publish(0, source="csv_import").generation_id
    g2 = e.publish(1).generation_id
    assert e.effective_id() == g2

    # ---- the rollback role lists the chain (no amounts) -------------------------
    conn = e.conn()
    chain = pr.list_chain(conn, w.owner, w.account, "positions")
    conn.close()
    assert chain["effective_generation_id"] == g2 and not chain["rolled_back"]
    assert [g["source_kind"] for g in chain["generations"]] == [
        "snaptrade",
        "csv_import",
    ]

    # ---- refusals: nothing written ----------------------------------------------
    assert e.refused(g1, g1) == "target_is_current"
    assert e.refused(g2, g1) == "stale_pointer"
    assert e.refused(_uid(), g2) == "target_not_found"
    hh = _household(w.admin(), w.s.core_db, w.owner, "h-other")
    other = _account(w.admin(), w.s.core_db, w.owner, hh, "Other ...0002")
    w.link(other, "csv_import")
    g_other = w.publish(
        cand(
            w,
            [pos(w.inst[1], "1", "10.00")],
            account_id=other,
            source_kind="csv_import",
        )
    ).generation_id
    assert e.refused(g_other, g2) == "target_other_account"
    assert e.refused(g1, g2, resource="activities") == "unsupported_resource"
    stranger = str(uuid.uuid4())
    assert e.refused(g1, g2, owner=stranger) == "no_effective_generation"

    # ---- PRD 21 steps 1-2 first: a live SnapTrade connector refuses -------------
    assert e.refused(g1, g2) == "connector_fence_open"
    e.connector("paused")

    # ---- dry run checks and writes nothing --------------------------------------
    before = e.state()
    dry = e.rollback(g1, g2, apply=False)
    assert not dry.applied and dry.to_source_kind == "csv_import"
    assert e.state() == before

    # ---- the rollback ------------------------------------------------------------
    out = e.rollback(g1, g2)
    assert (out.from_generation_no, out.to_generation_no) == (2, 1)
    assert e.effective_id() == g1
    row = _exec(
        w.admin(),
        f"SELECT from_generation_id, to_generation_id, to_source_kind, decided_by,"
        f" channel, reason, decision_sha256 FROM {mr.TABLE} WHERE id=%s",
        (out.decision_id,),
    ).fetchone()
    assert row == (
        g2,
        g1,
        "csv_import",
        "owner",
        "owner_session",
        REASON,
        out.decision_sha256,
    )
    assert w.count("canonical_generations") == 3  # nothing deleted
    assert w.count("ingest_receipts") == 3

    # ---- readers (pdp_reader) show the rolled-back generation, labelled ---------
    rconn = w.reader_conn()
    gen = SqlSession(rconn.cursor()).generation(w.owner, w.account, "positions", None)
    assert gen["id"] == g1
    assert int(gen["newer_published"]) == 1
    cur = rconn.cursor()
    cur.execute(
        pm_canonical._GENERATIONS_SQL, (w.owner,)
    )  # pylint: disable=protected-access
    rows = {r[2]: r for r in cur.fetchall()}
    assert set(rows) == {g1, g_other} and int(rows[g1][11]) == 1
    assert int(rows[g_other][11]) == 0
    rconn.close()

    # ---- least privilege and append-only ----------------------------------------
    rc = e.conn()
    _rejected(rc, f"UPDATE {mr.TABLE} SET reason='x'", code=ER_TABLE)
    _rejected(rc, f"DELETE FROM {mr.TABLE}", code=ER_TABLE)
    _rejected(rc, "UPDATE canonical_generations SET valid_as_of=NOW()", code=ER_COLUMN)
    _rejected(rc, "DELETE FROM canonical_generations", code=ER_TABLE)
    _rejected(rc, "SELECT amount FROM balances", code=(ER_TABLE, ER_COLUMN))
    _rejected(rc, "SELECT units FROM position_snapshots", code=(ER_TABLE, ER_COLUMN))
    _rejected(rc, "LOCK TABLES canonical_generations WRITE", code=(1044, ER_TABLE))
    rc.close()
    _rejected(w.admin(), f"UPDATE {mr.TABLE} SET reason='x'", code=ER_SIGNAL)
    _rejected(w.admin(), f"DELETE FROM {mr.TABLE}", code=ER_SIGNAL)

    # ---- a publish waits on the rollback's chain lock (and vice versa) ----------
    pub = w.publisher()
    _exec(pub, "SET SESSION innodb_lock_wait_timeout = 1")
    pub.begin()
    _exec(pub, sp.SQL_LOCK_CHAIN, (w.owner, w.account, "positions"))
    with pytest.raises(pr.RollbackFailed) as info:
        e.rollback(g2, g1, lock_wait=1)
    assert f"errno={ER_LOCK_WAIT}" in str(info.value)
    pub.rollback()
    pub.close()

    # ---- fences: a paused connector still refuses, the pointer stays ------------
    with pytest.raises(sp.PublishRefused) as refusal:
        e.publish(3)
    assert refusal.value.code == "connector_paused" and e.effective_id() == g1
    _exec(
        w.admin(),
        "UPDATE connector_bindings SET state='disconnected' WHERE id=%s",
        (w.binding,),
    )
    with pytest.raises(sp.PublishRefused) as refusal:
        e.publish(3)
    assert refusal.value.code == "connector_disconnected" and e.effective_id() == g1

    # ---- resume: a newer accepted publish supersedes the rollback normally ------
    _exec(
        w.admin(),
        "UPDATE connector_bindings SET state='ready' WHERE id=%s",
        (w.binding,),
    )
    r3 = e.publish(3, units="11")
    assert r3.outcome == sp.OUTCOME_PUBLISHED and r3.generation_no == 3
    assert r3.superseded_generation_id == g1 and e.effective_id() == r3.generation_id
    # an older candidate than the generation in force is archived, never effective
    assert e.publish(-1, units="3").outcome == sp.OUTCOME_ARCHIVED

    # ---- an erased target is refused; a SnapTrade target passes the fence -------
    receipt2 = _exec(
        w.admin(), "SELECT receipt_id FROM canonical_generations" " WHERE id=%s", (g2,)
    ).fetchone()[0]
    _exec(
        w.admin(), "UPDATE ingest_receipts SET status='erased' WHERE id=%s", (receipt2,)
    )
    assert e.refused(g2, r3.generation_id) == "target_erased"
    _exec(
        w.admin(),
        "UPDATE ingest_receipts SET status='committed' WHERE id=%s",
        (receipt2,),
    )
    # #1643: the in-force intervals keep history exact, so g2 (superseded before
    # g1's rollback period) is refused only by the open connector fence here
    assert e.refused(g2, r3.generation_id) == "connector_fence_open"

    # ---- owner excludes the account: the rollback then stays in place -----------
    assert e.refused(g1, r3.generation_id) == "connector_fence_open"
    e.exclude_link()  # connector still ready: the excluded link closes the fence
    e.rollback(g1, r3.generation_id)
    with pytest.raises(sp.PublishRefused) as refusal:
        e.publish(5, units="12")
    assert refusal.value.code == "source_link_missing" and e.effective_id() == g1
    assert w.count(mr.TABLE) == 2


def test_second_rollback_below_an_earlier_one_keeps_history(world: World):
    """#1640 review finding, fixed by #1643: a generation made effective again
    must not shadow a lower one in as-of reads. The interval table records each
    period in force, so the move is allowed and history stays exact.
    """
    e = Env(world)
    g1 = e.publish(0, source="csv_import").generation_id
    g2 = e.publish(1, source="csv_import").generation_id
    g3 = e.publish(2).generation_id
    e.connector("paused")
    e.rollback(g1, g3)
    instant = e.superseded_at(g3)  # T: the moment g1 came back into force
    assert e.as_of(instant) == g1
    e.connector("ready")
    g4 = e.publish(3).generation_id  # supersedes g1
    assert e.effective_id() == g4
    e.connector("paused")
    # before #1643 this was refused (history_conflict): the reopened window of
    # g2 would have answered the as-of read at T
    assert e.rollback(g2, g4).to_generation_no == 2
    assert e.as_of(instant) == g1
    assert e.as_of(None) == g2
    assert e.rollback(g1, g2).to_generation_no == 1
    assert e.as_of(instant) == g1 and e.as_of(None) == g1


def test_a_newer_snaptrade_generation_keeps_the_connector_fence(world: World):
    """PRD 21 steps 1-2 also apply when SnapTrade sits above the current one."""
    e = Env(world)
    g1 = e.publish(0, source="csv_import").generation_id
    g2 = e.publish(1, source="csv_import").generation_id
    g3 = e.publish(2).generation_id
    e.connector("disconnected")
    e.rollback(g2, g3)  # a disconnected connector closes the fence
    e.connector("ready")
    assert e.refused(g1, g2) == "connector_fence_open"  # g3 is SnapTrade
    e.exclude_link()
    assert e.rollback(g1, g2).to_generation_no == 1
    assert e.effective_id() == g1


def test_snaptrade_target_dry_run_passes_the_erasure_fence(world: World):
    e = Env(world)
    g1 = e.publish(0).generation_id
    g2 = e.publish(1, source="csv_import").generation_id
    # rolling away from CSV: no connector fence; the SnapTrade target is
    # checked against the publishers' erasure fence (role grants included)
    dry = e.rollback(g1, g2, apply=False)
    assert not dry.applied and dry.to_source_kind == "snaptrade"
    assert e.effective_id() == g2


@pytest.fixture(autouse=True)
def _drop_role(world: World):
    yield
    _exec(world.admin(), f"DROP ROLE IF EXISTS '{world.s.tag}_{mr.ROLE}'")
