"""Opt-in live test: FS-027 engine -> decision persister -> both publishers (#1606).

Runs the real migrations on a THROWAWAY MySQL 8.4 (the FS-028 ``world`` fixture),
then persists engine decisions as a user holding only the emitted
``pdp_reconciler`` grants and publishes as a user holding only ``pdp_publisher``.
Gated and guarded like ``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_DSN``, loopback
only, never port 3306, scratch schemas and users dropped afterwards)::

    docker run -d --rm --name pdp-smoke -p 127.0.0.1:34034:3306 \
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34034' pytest -m integration \
        tests/portfolio_db/test_decision_persister_live.py

All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals,too-many-statements
# ruff: noqa: S101,S608,D102,D103,F401,F811,T201

from __future__ import annotations

from datetime import date

import pymysql
import pytest
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    decisions as dp,
    snapshots as sp,
)
from portfolio_utils.portfolio_db.reconciliation import (
    reconcile_activities,
    reconcile_positions,
)

from .reconcile_helpers import ACCT, CUT, act, pos, snap, table
from .test_activity_publisher_live import cand, fix, row, val
from .test_ddl_live_smoke import (
    _connect,
    _exec,
    _offline,
    _uid,
    _user_for,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import (
    World,
    cand as snap_cand,
    pos as snap_pos,
    world,
)

pytestmark = pytest.mark.integration

DAY = date(2026, 11, 30)  # the activity rows' trade date
AUTO = {(ACCT, "activities"), (ACCT, "positions")}


def key(name: str) -> str:
    return f"snaptrade:bind1:{ACCT}:{name}"


def ev(name: str, cash: str, **kw):
    kw.setdefault("kind", "buy")
    return act("snaptrade", f"{ACCT}:{name}", DAY, cash=cash, **kw)


class Env:
    """The world plus a ``pdp_reconciler`` user and the three policy kinds."""

    def __init__(self, w: World) -> None:
        self.w = w
        self.user = _user_for(w.admin(), w.s.cfg, w.s.tag, "reconciler")
        w.s.users.append(self.user[0])
        # UNIQUE(owner, account, resource, effective_from): one per start time
        self.tolerance = self.policy("activities", "auto_within_tolerance", 1)
        self.cancel = self.policy("activities", "auto_source_cancellation", 2)
        self.positions = self.policy("positions", "auto_within_tolerance", 1)

    def policy(self, resource: str, mode: str, day: int) -> str:
        pid = _uid()
        _exec(
            self.w.admin(),
            "INSERT INTO approval_policies (id, owner_id, account_id, resource,"
            " mode, effective_from, policy_epoch) VALUES (%s,%s,%s,%s,%s,%s,1)",
            (pid, self.w.owner, self.w.account, resource, mode, date(2026, 1, day)),
        )
        return pid

    def reconciler(self):
        conn = _connect(self.w.s.cfg, self.w.s.core_db, *self.user)
        conn.autocommit(False)
        return conn

    def persist(self, evidence, c, **kw):
        kw.setdefault("approval_policy_id", self.tolerance)
        kw.setdefault("cancellation_policy_id", self.cancel)
        result = reconcile_activities(evidence, table(cutover=CUT), auto_approved=AUTO)
        conn = self.reconciler()
        try:
            return dp.persist_activity_decisions(
                conn,
                result,
                evidence,
                c,
                source_account_id=ACCT,
                database=self.w.s.core_db,
                **kw,
            )
        finally:
            conn.close()

    def publish(self, c, approvals):
        conn = self.w.publisher()
        try:
            return ap.publish_activities(
                conn, c, approvals=approvals, database=self.w.s.core_db
            )
        finally:
            conn.close()

    def owner_decision(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, ref: str, outcome: str, klass: str, review: str, did: str | None = None
    ) -> str:
        """Insert an owner row bound to the reviewed batch hash (#1571, #1626)."""
        did = did or _uid()
        _exec(
            self.w.admin(),
            "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
            " compared_source_kind, discrepancy_class, outcome, decided_by,"
            " decided_at, policy_epoch, owner_review_sha256) VALUES"
            " (%s,%s,%s,'snaptrade',%s,%s,'owner',NOW(6),1,%s)",
            (did, self.w.owner, ref, klass, outcome, review),
        )
        return did

    def decisions(self) -> int:
        return self.w.count("reconciliation_decisions")


def rows3(w: World):
    a1 = row(w, key("A"), amount="-10")
    b1 = row(w, key("B"), amount="-20", activity_class="dividend")
    c1 = row(w, key("C"), amount="-30", activity_class="dividend")
    run1 = [
        ev("A", "-10"),
        ev("B", "-20", kind="dividend"),
        ev("C", "-30", kind="dividend", flags=("source_flagged",)),
    ]
    return a1, b1, c1, run1


def test_engine_to_persister_to_both_publishers(world: World):
    e = Env(world)
    w = e.w
    a1, b1, c1, run1 = rows3(w)
    first, held = cand(w, [a1, b1], "batch:1"), cand(w, [c1], "batch:held")

    # ---- run 1: two new activities and one held (flagged) row --------------------
    dry = e.persist(run1, first)  # default: dry run
    assert dry.applied is False and dry.counts["inserted"] == 2
    assert e.decisions() == 0
    rep1 = e.persist(run1, first, apply=True)
    assert rep1.counts["inserted"] == 2 and e.decisions() == 2
    assert e.publish(first, rep1.approvals).counts["created"] == 2
    hrep = e.persist(run1, held, apply=True)
    assert hrep.statuses[key("C")] == "held" and hrep.approvals == {}

    # ---- run 2: A cancelled at source, B corrected, C still held -----------------
    a2 = fix(a1, lifecycle="cancelled")
    b2 = fix(b1, amount=val("-25"))
    second = cand(w, [a2, b2], "batch:2")
    run2 = run1 + [
        ev("A", "-10", revision=2, status="cancelled"),
        ev("B", "-25", kind="dividend", revision=2),
    ]
    # manual first: without the cancellation opt-in the cancellation waits
    pending = e.persist(run2, second, apply=True, cancellation_policy_id=None)
    assert pending.statuses[key("A")] == "owner_pending"
    assert key("A") not in pending.approvals
    rep2 = e.persist(run2, second, apply=True)
    assert rep2.statuses[key("A")] == "cancellation"
    res = e.publish(second, rep2.approvals)
    assert (res.counts["cancelled"], res.counts["corrected"]) == (1, 1)

    # the held row is refused, by its persisted (deferred) decision or by none
    found = _exec(
        w.admin(),
        "SELECT id, outcome, decided_by, policy_epoch, approval_policy_id"
        " FROM reconciliation_decisions WHERE candidate_ref=%s",
        (held.revision_ref(c1),),
    ).fetchall()
    assert [tuple(r[1:]) for r in found] == [("deferred", "auto_policy", 1, None)]
    with pytest.raises(ap.PublishRefused) as info:
        e.publish(held, {key("C"): found[0][0]})
    assert info.value.code == "approval_not_accepted"
    hrep2 = e.persist(run2, held, apply=True)
    assert hrep2.counts["existing"] == 1 and hrep2.approvals == {}

    # ---- idempotent re-run: nothing new is written ---------------------------------
    before = e.decisions()
    again = e.persist(run2, second, apply=True)
    assert again.counts["inserted"] == 0 and e.decisions() == before
    assert again.approvals == rep2.approvals

    # ---- hostile binding: run-1 engine output cannot approve the correction ------
    with pytest.raises(dp.PersistRefused) as info:
        e.persist(run1, cand(w, [b2], "batch:x"), apply=True)
    assert info.value.code == "revision_mismatch"
    assert e.decisions() == before

    # ---- snapshot publisher through the same persister ---------------------------
    sc = snap_cand(w, [snap_pos(w.inst[0], "10", "1000.00")])
    s_ev = snap(
        "snaptrade",
        [pos("snaptrade", "p1", qty="10", value="1000.00", day=sc.valid_as_of.date())],
        day=sc.valid_as_of.date(),
    )
    pos_result = reconcile_positions([s_ev], table(cutover=CUT), auto_approved=AUTO)
    conn = e.reconciler()
    try:
        srep = dp.persist_snapshot_decision(
            conn,
            pos_result,
            s_ev,
            sc,
            source_account_id=ACCT,
            approval_policy_id=e.positions,
            database=w.s.core_db,
            apply=True,
        )
    finally:
        conn.close()
    conn = w.publisher()
    try:
        out = sp.publish_snapshot(
            conn,
            sc,
            approval_ref=srep.approvals[sc.candidate_ref],
            database=w.s.core_db,
        )
    finally:
        conn.close()
    assert out.outcome == "published" and out.row_count == 1

    # ---- least privilege: reconciler cannot rewrite; publisher cannot write --------
    conn = e.reconciler()
    for sql in (
        "UPDATE reconciliation_decisions SET outcome = 'accepted'",
        "DELETE FROM reconciliation_decisions",
        "INSERT INTO approval_policies (id, owner_id, resource, effective_from,"
        " policy_epoch) VALUES (UUID(), 'x', 'activities', NOW(), 1)",
        "SELECT COUNT(*) FROM activities",
    ):
        with pytest.raises(pymysql.MySQLError) as err:
            _exec(conn, sql)
        assert err.value.args[0] in (1142, 1143), sql
    conn.rollback()
    conn.close()
    conn = w.publisher()
    with pytest.raises(pymysql.MySQLError) as err:
        _exec(
            conn,
            "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
            " compared_source_kind, discrepancy_class, outcome, decided_by,"
            " decided_at, policy_epoch) VALUES (UUID(), %s, 'x', 'snaptrade',"
            " 'none', 'accepted', 'owner', NOW(6), 1)",
            (w.owner,),
        )
    assert err.value.args[0] == 1142
    conn.rollback()
    conn.close()
    print(
        "live counts:",
        {
            "decisions": e.decisions(),
            "activities": w.count("activities"),
            "activity_revisions": w.count("activity_revisions"),
            "receipts": w.count("ingest_receipts"),
            "generations": w.count("canonical_generations"),
        },
    )


def test_owner_decisions_win_live(world: World):
    """Check owner rejections, later owner holds and owner-accepted cancellations.

    An owner rejection is kept; a later owner hold beats a stale approval; an
    owner acceptance of a cancelled revision publishes it under manual first.
    """
    e = Env(world)
    w = e.w
    a1, b1, _c1, run1 = rows3(w)
    first = cand(w, [a1, b1], "batch:1")

    # an owner rejection recorded before the run is never overridden
    rej = e.owner_decision(
        first.revision_ref(b1), "rejected", "owner_rejected", first.candidate_sha256
    )
    rep = e.persist(run1, first, apply=True)
    assert rep.statuses[key("B")] == "owner_rejected" and key("B") not in rep.approvals
    rows = _exec(
        w.admin(),
        "SELECT id FROM reconciliation_decisions WHERE candidate_ref=%s",
        (first.revision_ref(b1),),
    ).fetchall()
    assert [r[0] for r in rows] == [rej]

    # an owner hold recorded AFTER the persist beats the stale approval
    only_a = cand(w, [a1], "batch:a")
    arep = e.persist(run1, only_a, apply=True)
    e.owner_decision(
        only_a.revision_ref(a1), "deferred", "owner_review", only_a.candidate_sha256
    )
    with pytest.raises(ap.PublishRefused) as info:
        e.publish(only_a, arep.approvals)
    assert info.value.code == "approval_overridden"
    assert w.count("activities") == 0

    # manual first: the owner accepts the source cancellation of a published row
    b_only = cand(w, [replace_key(w, b1, "D")], "batch:d")
    d1 = b_only.rows[0]
    run_d = [ev("D", "-20", kind="dividend")]
    drep = e.persist(run_d, b_only, apply=True)
    assert e.publish(b_only, drep.approvals).counts["created"] == 1
    d2 = fix(d1, lifecycle="cancelled")
    cancel = cand(w, [d2], "batch:d2")
    run_d2 = run_d + [ev("D", "-20", kind="dividend", revision=2, status="cancelled")]
    pend = e.persist(run_d2, cancel, apply=True, cancellation_policy_id=None)
    assert pend.statuses[key("D")] == "owner_pending"
    mine = e.owner_decision(
        cancel.revision_ref(d2), "accepted", "none", cancel.candidate_sha256
    )
    ok = e.persist(run_d2, cancel, apply=True, cancellation_policy_id=None)
    assert ok.approvals == {key("D"): mine}
    assert e.publish(cancel, ok.approvals).counts["cancelled"] == 1


def test_owner_approval_of_another_batch_is_not_chosen_live(world: World):
    """Two owner approvals of one ref under different batch hashes (#1626).

    The owner approves batch A (the cancellation plus another row), then batch B
    (the cancellation alone). A's approval has the lower id; the persister must
    still hand the publisher B's approval, and B publishes.
    """
    e = Env(world)
    w = e.w
    _a1, b1, _c1, _run1 = rows3(w)
    base = cand(w, [replace_key(w, b1, "D")], "batch:d")
    d1 = base.rows[0]
    run_d = [ev("D", "-20", kind="dividend")]
    assert (
        e.publish(base, e.persist(run_d, base, apply=True).approvals).counts["created"]
        == 1
    )
    d2 = fix(d1, lifecycle="cancelled")
    run_d2 = run_d + [ev("D", "-20", kind="dividend", revision=2, status="cancelled")]
    batch_a = cand(w, [d2, replace_key(w, b1, "E")], "batch:a")
    batch_b = cand(w, [d2], "batch:b")
    ref = batch_b.revision_ref(d2)
    assert batch_a.revision_ref(d2) == ref
    assert batch_a.candidate_sha256 != batch_b.candidate_sha256

    low = e.owner_decision(
        ref, "accepted", "none", batch_a.candidate_sha256, did="0" + _uid()[1:]
    )
    only_a = e.persist(run_d2, batch_b, apply=True, cancellation_policy_id=None)
    assert only_a.statuses[key("D")] == "owner_pending"
    assert key("D") not in only_a.approvals

    high = e.owner_decision(
        ref, "accepted", "none", batch_b.candidate_sha256, did="f" + _uid()[1:]
    )
    assert low < high
    ok = e.persist(run_d2, batch_b, apply=True, cancellation_policy_id=None)
    assert ok.statuses[key("D")] == "owner_accepted"
    assert ok.approvals == {key("D"): high}
    assert e.publish(batch_b, ok.approvals).counts["cancelled"] == 1


def replace_key(w: World, r, name: str):
    return row(
        w,
        key(name),
        amount=format(r.amount.value, "f"),
        activity_class=r.activity_class,
    )
