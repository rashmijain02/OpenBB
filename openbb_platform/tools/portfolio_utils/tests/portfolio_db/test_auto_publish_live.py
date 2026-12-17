"""Opt-in live test: auto-publish policy versions, pause and revoke (FS-037, #1578).

Runs core, facts, publication, compat, policy uniqueness and
``migrate_auto_publish`` as ``pdp_migrator`` on a THROWAWAY MySQL 8.4 (the FS-028
``world`` fixture), applies the emitted grants, then works only as users holding
the restricted roles: the owner path as ``pdp_owner_control``, the gate and the
#1606 persister as ``pdp_reconciler``, the publisher as ``pdp_publisher``.
Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_DSN``, loopback
only, never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-1578 -p 127.0.0.1:34100:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34100' pytest -m integration \
        tests/portfolio_db/test_auto_publish_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals,too-many-statements
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811,T201

from __future__ import annotations

from datetime import timedelta

import pymysql
import pytest
from portfolio_utils.portfolio_db import (
    migrate_auto_publish as ma,
    migrate_policy_uniqueness as mpu,
)
from portfolio_utils.portfolio_db.policy import (
    auto_publish as ap,
    owner_policies as op,
)
from portfolio_utils.portfolio_db.publish import snapshots as sp
from portfolio_utils.portfolio_db.reconciliation import reconcile_positions

from .reconcile_helpers import ACCT, CUT, pos, snap, table
from .test_ddl_live_smoke import (
    _connect,
    _exec,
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
    cand as snap_cand,
    pos as snap_pos,
    world,
)

pytestmark = pytest.mark.integration

ON = {ap.ENABLE_ENV: "1"}
AUTO = {(ACCT, "positions")}
ADAPTER, NORM = op.schema_versions("positions")
ER_SIGNAL, ER_TABLE, ER_COLUMN, ER_LOCK_WAIT = 1644, 1142, 1143, 1205


class Env:
    def __init__(self, w: World, monkeypatch) -> None:
        self.w = w
        assert _run_portfolio(w.s, mpu.MIGRATION) == 0
        self.grants("roles")  # phase 1 first: the preflight reads approval_policies
        # F3 preflight: an open auto row without an account refuses --apply and
        # is reported, never ended; once the owner resolves it, apply proceeds
        legacy = _uid()
        _exec(
            w.admin(),
            "INSERT INTO approval_policies (id, owner_id, resource, mode,"
            " effective_from, policy_epoch) VALUES"
            " (%s,%s,'positions','auto_within_tolerance',NOW(6),1)",
            (legacy, w.owner),
        )
        assert _run_portfolio(w.s, ma.MIGRATION) == 2
        assert self.open_rows(legacy) == 1  # refused, nothing ended
        _exec(
            w.admin(),
            "UPDATE approval_policies SET effective_to = NOW(6) WHERE id = %s",
            (legacy,),
        )
        self.preflight_refusals = 1
        for _ in range(2):  # the second run is a recorded no-op
            assert _run_portfolio(w.s, mpu.MIGRATION) == 0
            assert _run_portfolio(w.s, ma.MIGRATION) == 0
        self.grants("tables")
        self.owner_user = _user_for(w.admin(), w.s.cfg, w.s.tag, "owner_control")
        self.rec_user = _user_for(w.admin(), w.s.cfg, w.s.tag, "reconciler")
        w.s.users += [self.owner_user[0], self.rec_user[0]]
        _exec(
            w.admin(),
            "INSERT INTO account_source_links (id, owner_id, account_id,"
            " source_kind, source_key, effective_from, active_marker, link_state)"
            " VALUES (%s,%s,%s,'snaptrade','snaptrade:b1:acct-0001',NOW(6),1,"
            "'included')",
            (_uid(), w.owner, w.account),
        )
        monkeypatch.setenv(ap.ENABLE_ENV, "1")

    def grants(self, phase: str) -> None:
        lines: list[str] = []
        assert ma.run([f"--emit-grants={phase}"], out=lines.append) == 0
        text = "\n".join(lines)
        for stmt in _scoped(text, self.w.s.tag, "openbb_portfolio", self.w.s.core_db):
            _exec(self.w.admin(), stmt)

    def open_rows(self, pid: str) -> int:
        return int(
            _exec(
                self.w.admin(),
                "SELECT COUNT(*) FROM approval_policies WHERE id = %s"
                " AND effective_to IS NULL",
                (pid,),
            ).fetchone()[0]
        )

    def conn(self, user, lock_wait: int | None = None):
        c = _connect(self.w.s.cfg, self.w.s.core_db, *user)
        c.autocommit(False)
        if lock_wait is not None:
            _exec(c, f"SET SESSION innodb_lock_wait_timeout = {int(lock_wait)}")
        return c

    def store(self, lock_wait=None) -> op.MySqlAutoPublishPolicyStore:
        return op.MySqlAutoPublishPolicyStore(
            connect=lambda: self.conn(self.owner_user, lock_wait),
            database=self.w.s.core_db,
        )

    def create(self, epoch: int, resources=("positions",), **kw) -> op.PolicyChange:
        return self.store().create(
            op.CreateRequest(
                owner_id=self.w.owner,
                accounts=(self.w.account,),
                resources=resources,
                expected_epoch=epoch,
                **kw,
            )
        )

    def open_modes(self, resource: str) -> list[str]:
        return sorted(
            r[0]
            for r in _exec(
                self.w.admin(),
                "SELECT mode FROM approval_policies WHERE owner_id=%s AND"
                " account_id=%s AND resource=%s AND effective_to IS NULL",
                (self.w.owner, self.w.account, resource),
            ).fetchall()
        )

    def candidate(self, day: int, epoch: int, **kw):
        kw.setdefault("adapter_version", ADAPTER)
        kw.setdefault("normalizer_version", NORM)
        return snap_cand(
            self.w,
            [snap_pos(self.w.inst[0], "10", "1000.00")],
            as_of=T0 + timedelta(days=day),
            epoch=epoch,
            **kw,
        )

    def gate(self, c) -> ap.AutoPublishReport:
        ev = snap(
            "snaptrade",
            [
                pos(
                    "snaptrade",
                    "p1",
                    qty="10",
                    value="1000.00",
                    day=c.valid_as_of.date(),
                )
            ],
            day=c.valid_as_of.date(),
        )
        result = reconcile_positions([ev], table(cutover=CUT), auto_approved=AUTO)
        conn = self.conn(self.rec_user)
        try:
            return ap.auto_publish_snapshot(
                conn,
                result,
                ev,
                c,
                source_account_id=ACCT,
                apply=True,
                database=self.w.s.core_db,
                env=ON,
            )
        finally:
            conn.close()

    def publish(self, c, ref, fault=None):
        conn = self.w.publisher()
        try:
            kw = {} if fault is None else {"fault": fault}
            return sp.publish_snapshot(
                conn, c, approval_ref=ref, database=self.w.s.core_db, **kw
            )
        finally:
            conn.close()

    def rows(self):
        return _exec(
            self.w.admin(),
            "SELECT id, mode, effective_to IS NULL, ended_reason, policy_epoch"
            " FROM approval_policies WHERE owner_id=%s ORDER BY effective_from, id",
            (self.w.owner,),
        ).fetchall()

    def epoch(self) -> int:
        return int(
            _exec(
                self.w.admin(),
                "SELECT MAX(epoch) FROM policy_epochs WHERE owner_id=%s",
                (self.w.owner,),
            ).fetchone()[0]
        )


def test_version_auto_publish_revoke_and_pause(world: World, monkeypatch):
    e = Env(world, monkeypatch)
    w = e.w

    # ---- off by default: no policy, the gate sends the batch to review ----------
    c0 = e.candidate(0, 1)
    out = e.gate(c0)
    assert (out.route, out.exceptions) == (ap.ROUTE_REVIEW, (ap.EXC_NEW_ACCOUNT,))

    # ---- owner creates version 2 bound to the account and positions -------------
    v = e.create(1)
    assert v.policy_epoch == 2 and len(v.policy_ids) == 1 and e.epoch() == 2

    # ---- a clean batch at the version's epoch auto-publishes ---------------------
    c1 = e.candidate(1, 2)
    out = e.gate(c1)
    assert out.route == ap.ROUTE_AUTO, out
    ref = out.persist.approvals[c1.candidate_ref]
    assert e.publish(c1, ref).outcome == sp.OUTCOME_PUBLISHED

    # ---- revoke waits for an in-flight publish, then takes effect ---------------
    c2 = e.candidate(2, 2)
    ref2 = e.gate(c2).persist.approvals[c2.candidate_ref]
    c3 = e.candidate(3, 2)
    ref3 = e.gate(c3).persist.approvals[c3.candidate_ref]
    blocked: list[int] = []

    def fault(at: str) -> None:
        if at == "before_commit":
            with pytest.raises(pymysql.MySQLError) as info:
                e.store(lock_wait=1).revoke(w.owner, 2)
            blocked.append(info.value.args[0])

    assert e.publish(c2, ref2, fault).outcome == sp.OUTCOME_PUBLISHED
    assert blocked == [ER_LOCK_WAIT]
    r = e.store().revoke(w.owner, 2)
    assert (r.ended, r.policy_epoch) == (1, 3)
    # a publish that began under the old epoch refuses after the revoke
    with pytest.raises(sp.PublishRefused) as refused:
        e.publish(c3, ref3)
    assert refused.value.code == "policy_epoch_changed"
    # and a new batch at the new epoch is no longer bound (no open policy
    # names the account any more, so it is new to auto-publish again)
    out = e.gate(e.candidate(4, 3))
    assert out.route == ap.ROUTE_REVIEW and out.exceptions == (ap.EXC_NEW_ACCOUNT,)

    # ---- version 4: a schema change pauses the scope and goes to review ---------
    assert e.create(3).policy_epoch == 4
    # batch A is gated and its automatic decision persisted before the pause
    ca = e.candidate(7, 4)
    out = e.gate(ca)
    assert out.route == ap.ROUTE_AUTO, out
    ref_a = out.persist.approvals[ca.candidate_ref]
    # batch B: a schema change pauses the scope and goes to review
    out = e.gate(e.candidate(5, 4, normalizer_version="snaptrade-normalize/2"))
    assert out.route == ap.ROUTE_REVIEW and out.exceptions == (ap.EXC_SCHEMA,)
    assert len(out.paused) == 1
    last = e.rows()[-1]
    assert (last[2], last[3]) == (0, "paused:schema_change")
    out = e.gate(e.candidate(6, 4))  # clean, but the scope stays paused
    assert out.route == ap.ROUTE_REVIEW and out.exceptions == (ap.EXC_NEW_ACCOUNT,)
    assert e.epoch() == 4  # a pause ends rows; it does not bump the epoch
    # F2: batch A's persisted approval is still at the current epoch, but its
    # policy is paused, so the publisher refuses it
    with pytest.raises(sp.PublishRefused) as refused:
        e.publish(ca, ref_a)
    assert refused.value.code == "approval_policy_ended"
    paused_refusals = 1

    # ---- database rules, as the restricted roles --------------------------------
    paused_id = last[0]
    owner = e.conn(e.owner_user)
    try:
        _rejected(
            owner,
            "INSERT INTO approval_policies (id, owner_id, resource, mode,"
            " effective_from, policy_epoch) VALUES"
            " (%s,%s,'positions','auto_within_tolerance',NOW(6),4)",
            (_uid(), w.owner),
            ER_SIGNAL,
        )
        _rejected(
            owner,
            "UPDATE approval_policies SET effective_to = NULL, ended_reason = NULL"
            " WHERE id = %s",
            (paused_id,),
            ER_SIGNAL,
        )
        _rejected(
            owner,
            "UPDATE approval_policies SET mode = 'manual' WHERE id = %s",
            (paused_id,),
            ER_COLUMN,
        )
        _rejected(
            owner,
            "UPDATE approval_policies SET effective_to = '2099-01-01', ended_reason = 'x'"
            " WHERE id = %s",
            (paused_id,),
            ER_SIGNAL,
        )  # moving the end into the future would reopen it
    finally:
        owner.rollback()
        owner.close()
    rec = e.conn(e.rec_user)
    try:
        for sql, code in (
            (
                "INSERT INTO approval_policies (id, owner_id, account_id, resource,"
                " mode, effective_from, policy_epoch) VALUES (UUID(), 'x', 'y',"
                " 'positions', 'auto_within_tolerance', NOW(6), 1)",
                ER_TABLE,
            ),
            (
                "INSERT INTO policy_epochs (owner_id, epoch, changed_at, reason_class)"
                " VALUES ('x', 9, NOW(6), 'x')",
                ER_TABLE,
            ),
            (
                "UPDATE approval_policies SET tolerance = NULL",
                ER_COLUMN,
            ),
        ):
            _rejected(rec, sql, None, code)
        _rejected(
            rec,
            "UPDATE approval_policies SET effective_to = NULL, ended_reason = NULL"
            " WHERE id = %s",
            (paused_id,),
            ER_SIGNAL,
        )
        _rejected(
            rec,
            "UPDATE approval_policies SET effective_to = '2099-01-01', ended_reason = 'x'"
            " WHERE id = %s",
            (paused_id,),
            ER_SIGNAL,
        )  # moving the end into the future would reopen it
    finally:
        rec.rollback()
        rec.close()
    # even the admin cannot move a frozen column (trigger, not grants)
    _rejected(
        w.admin(),
        "UPDATE approval_policies SET resource = 'balances' WHERE id = %s",
        (paused_id,),
        ER_SIGNAL,
    )

    # ---- F1: v5 binds cancellations, v6 does not; v6 ends v5's cancel row --------
    tol, can = ap.TOLERANCE_MODE, ap.CANCEL_MODE
    v5 = e.create(4, ("activities",), include_source_cancellations=True)
    assert v5.policy_epoch == 5 and e.open_modes("activities") == sorted([can, tol])
    v6 = e.create(5, ("activities",))
    assert (v6.policy_epoch, v6.ended) == (6, 2)
    assert e.open_modes("activities") == [tol]
    adapter, norm = op.schema_versions("activities")
    facts = ap.BatchFacts(
        account_id=w.account,
        resource="activities",
        source_kind="snaptrade",
        adapter_version=adapter,
        normalizer_version=norm,
        rows=1,
        corrections=0,
        breaches=0,
    )
    rec = e.conn(e.rec_user)
    try:
        report, ids = ap._route(  # pylint: disable=protected-access
            rec,
            facts,
            owner_id=w.owner,
            epoch=6,
            apply=False,
            database=w.s.core_db,
            now=ap._utcnow,  # pylint: disable=protected-access
            env=ON,
        )
    finally:
        rec.close()
    assert report is None and ids[tol] == v6.policy_ids[0] and ids[can] is None

    # ---- F5: ended_reason vocabulary; only an auto row can be paused -------------
    manual = _uid()
    _exec(
        w.admin(),
        "INSERT INTO approval_policies (id, owner_id, account_id, resource, mode,"
        " effective_from, policy_epoch) VALUES (%s,%s,%s,'positions','manual',"
        "NOW(6),6)",
        (manual, w.owner, w.account),
    )
    open_tol = v6.policy_ids[0]
    reason_refusals = 0
    for user, sql, pid in (
        (e.rec_user, "paused:schema_change", manual),  # gate cannot end a manual row
        (e.owner_user, "paused:threshold_breach", manual),
        (e.owner_user, "x", open_tol),  # not in the vocabulary
        (e.rec_user, "paused:something_else", open_tol),
    ):
        c = e.conn(user)
        try:
            _rejected(
                c,
                "UPDATE approval_policies SET effective_to = NOW(6),"
                " ended_reason = %s WHERE id = %s",
                (sql, pid),
                ER_SIGNAL,
            )
            reason_refusals += 1
        finally:
            c.rollback()
            c.close()
    assert e.open_rows(manual) == 1 and e.open_rows(open_tol) == 1
    # the allowed vocabulary still works (rolled back)
    c = e.conn(e.rec_user)
    try:
        _exec(
            c,
            "UPDATE approval_policies SET effective_to = NOW(6),"
            " ended_reason = 'paused:threshold_breach' WHERE id = %s",
            (open_tol,),
        )
    finally:
        c.rollback()
        c.close()

    rows = e.rows()
    print(
        "live counts:",
        {
            "preflight_refusals": e.preflight_refusals,
            "paused_publish_refusals": paused_refusals,
            "reason_refusals": reason_refusals,
            "policies": len(rows),
            "open": sum(1 for r in rows if r[2]),
            "epoch": e.epoch(),
            "generations": w.count("canonical_generations"),
            "decisions": w.count("reconciliation_decisions"),
        },
    )
    assert w.count("canonical_generations") == 2
