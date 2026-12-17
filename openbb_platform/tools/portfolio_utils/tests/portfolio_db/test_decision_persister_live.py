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
# ruff: noqa: S101,S608,D103,F401,F811,T201

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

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

from .reconcile_helpers import ACCT, AFTER, CUT, act, pos, snap, table
from .test_activity_publisher_live import KEY_A, KEY_B, cand, fix, row, val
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

KEY_C = "snaptrade:bind1:acct1:cccc"
AUTO = {(ACCT, "activities"), (ACCT, "positions")}


def _policy(w: World, resource: str) -> str:
    pid = _uid()
    _exec(
        w.admin(),
        "INSERT INTO approval_policies (id, owner_id, resource, mode,"
        " effective_from, policy_epoch) VALUES"
        " (%s,%s,%s,'auto_within_tolerance','2026-01-01',1)",
        (pid, w.owner, resource),
    )
    return pid


def _decisions(w: World) -> int:
    return w.count("reconciliation_decisions")


def test_engine_to_persister_to_both_publishers(world: World):
    w = world
    user = _user_for(w.admin(), w.s.cfg, w.s.tag, "reconciler")
    w.s.users.append(user[0])

    def reconciler():
        conn = _connect(w.s.cfg, w.s.core_db, *user)
        conn.autocommit(False)
        return conn

    act_policy = _policy(w, "activities")
    pos_policy = _policy(w, "positions")

    def persist(result, bindings, **kw):
        conn = reconciler()
        try:
            kw.setdefault("resource", "activities")
            kw.setdefault("approval_policy_id", act_policy)
            return dp.persist_decisions(
                conn,
                result,
                tuple(bindings),
                owner_id=w.owner,
                account_id=w.account,
                source_kind="snaptrade",
                policy_epoch=1,
                database=w.s.core_db,
                **kw,
            )
        finally:
            conn.close()

    def publish(c, approvals):
        conn = w.publisher()
        try:
            return ap.publish_activities(
                conn, c, approvals=approvals, database=w.s.core_db
            )
        finally:
            conn.close()

    # ---- run 1: two new activities and one held (flagged) row --------------------
    a1, b1 = row(w, KEY_A), row(w, KEY_B, activity_class="dividend")
    c1 = row(w, KEY_C, activity_class="dividend", amount="7")
    first = cand(w, [a1, b1], "batch:1")
    held = cand(w, [c1], "batch:held")
    ev1 = [
        act("snaptrade", "A", AFTER),
        act("snaptrade", "B", AFTER),
        act("snaptrade", "C", AFTER, flags=("source_flagged",)),
    ]
    res1 = reconcile_activities(ev1, table(cutover=CUT), auto_approved=AUTO)
    bind1 = [
        dp.DecisionBinding("snaptrade:A#r1", first.revision_ref(a1)),
        dp.DecisionBinding("snaptrade:B#r1", first.revision_ref(b1)),
        dp.DecisionBinding("snaptrade:C#r1", held.revision_ref(c1)),
    ]
    dry = persist(res1, bind1)  # default: dry run
    assert dry.applied is False and dry.counts["inserted"] == 3
    assert _decisions(w) == 0
    rep1 = persist(res1, bind1, apply=True)
    assert rep1.counts["inserted"] == 3 and _decisions(w) == 3
    approvals = {
        KEY_A: rep1.approvals[first.revision_ref(a1)],
        KEY_B: rep1.approvals[first.revision_ref(b1)],
    }
    assert publish(first, approvals).counts["created"] == 2

    # ---- run 2: A cancelled at source, B corrected, C still held -----------------
    a2 = fix(a1, lifecycle="cancelled")
    b2 = fix(b1, amount=val("-1500.30"))
    second = cand(w, [a2, b2], "batch:2")
    ev2 = ev1 + [
        act("snaptrade", "A", AFTER, revision=2, status="cancelled"),
        act("snaptrade", "B", AFTER, cash="99.99", revision=2),
    ]
    res2 = reconcile_activities(ev2, table(cutover=CUT), auto_approved=AUTO)
    bind2 = [
        dp.DecisionBinding("snaptrade:A#r2", second.revision_ref(a2)),
        dp.DecisionBinding("snaptrade:B#r2", second.revision_ref(b2)),
        dp.DecisionBinding("snaptrade:C#r1", held.revision_ref(c1)),
    ]
    rep2 = persist(res2, bind2, apply=True)
    assert rep2.counts["inserted"] == 2 and rep2.counts["existing"] == 1
    assert rep2.statuses[held.revision_ref(c1)] == "held"
    assert rep2.statuses[second.revision_ref(a2)] == "cancellation"
    res = publish(
        second,
        {
            KEY_A: rep2.approvals[second.revision_ref(a2)],
            KEY_B: rep2.approvals[second.revision_ref(b2)],
        },
    )
    assert (res.counts["cancelled"], res.counts["corrected"]) == (1, 1)

    # the held row is refused, by its persisted (deferred) decision or by none
    held_id = _exec(
        w.admin(),
        "SELECT id, outcome, decided_by, policy_epoch FROM reconciliation_decisions"
        " WHERE candidate_ref=%s",
        (held.revision_ref(c1),),
    ).fetchall()
    assert [(r[1], r[2], r[3]) for r in held_id] == [("deferred", "auto_policy", 1)]
    with pytest.raises(ap.PublishRefused) as info:
        publish(held, {KEY_C: held_id[0][0]})
    assert info.value.code == "approval_not_accepted"
    assert held.revision_ref(c1) not in rep2.approvals

    # ---- idempotent re-run: nothing new is written ---------------------------------
    before = _decisions(w)
    again = persist(res2, bind2, apply=True)
    assert again.counts["inserted"] == 0 and _decisions(w) == before
    assert again.approvals == rep2.approvals

    # ---- snapshot publisher through the same persister ---------------------------
    api = snap("snaptrade", [pos("snaptrade", "p1", day=AFTER)], day=AFTER)
    pos_result = reconcile_positions([api], table(cutover=CUT), auto_approved=AUTO)
    (pd,) = [d for d in pos_result.decisions if d.candidate_ref == api.snapshot_id]
    assert pd.outcome == "accepted"
    sc = snap_cand(w, [snap_pos(w.inst[0], "10", "1000.00")])
    srep = persist(
        pos_result,
        [dp.DecisionBinding(api.snapshot_id, sc.candidate_ref)],
        resource="positions",
        approval_policy_id=pos_policy,
        apply=True,
    )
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

    # ---- the reconciler role cannot rewrite or remove a decision ------------------
    conn = reconciler()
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
    # counts for the report (ids and counts only)
    print(
        "live counts:",
        {
            "decisions": _decisions(w),
            "activities": w.count("activities"),
            "activity_revisions": w.count("activity_revisions"),
            "receipts": w.count("ingest_receipts"),
        },
    )


def test_owner_rejection_survives_engine_runs_live(world: World):
    w = world
    user = _user_for(w.admin(), w.s.cfg, w.s.tag, "reconciler")
    w.s.users.append(user[0])
    pid = _policy(w, "activities")
    a1 = row(w, KEY_A)
    c = cand(w, [a1])
    owner_id = _uid()
    _exec(
        w.admin(),
        "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref,"
        " compared_source_kind, discrepancy_class, outcome, decided_by, decided_at,"
        " policy_epoch) VALUES (%s,%s,%s,'snaptrade','owner_rejected','rejected',"
        "'owner',NOW(6),1)",
        (owner_id, w.owner, c.revision_ref(a1)),
    )
    res = reconcile_activities(
        [act("snaptrade", "A", AFTER)], table(cutover=CUT), auto_approved=AUTO
    )
    conn = _connect(w.s.cfg, w.s.core_db, *user)
    conn.autocommit(False)
    try:
        rep = dp.persist_decisions(
            conn,
            res,
            (dp.DecisionBinding("snaptrade:A#r1", c.revision_ref(a1)),),
            owner_id=w.owner,
            account_id=w.account,
            resource="activities",
            source_kind="snaptrade",
            policy_epoch=1,
            approval_policy_id=pid,
            database=w.s.core_db,
            apply=True,
        )
    finally:
        conn.close()
    assert rep.statuses[c.revision_ref(a1)] == "owner_rejected"
    assert rep.approvals == {}
    rows = _exec(
        w.admin(),
        "SELECT id, outcome FROM reconciliation_decisions WHERE candidate_ref=%s",
        (c.revision_ref(a1),),
    ).fetchall()
    assert [tuple(r) for r in rows] == [(owner_id, "rejected")]
    with pytest.raises(ap.PublishRefused) as info:
        conn = w.publisher()
        try:
            ap.publish_activities(
                conn, c, approvals={KEY_A: owner_id}, database=w.s.core_db
            )
        finally:
            conn.close()
    assert info.value.code == "approval_not_accepted"
