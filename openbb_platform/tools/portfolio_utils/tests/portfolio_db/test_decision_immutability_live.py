"""Opt-in live test: owner approvals bind to the reviewed batch; no DELETE (#1626).

Runs on the FS-028 ``world`` (which applies ``migrate_owner_decisions`` and
``migrate_decision_immutability`` as ``pdp_migrator``) plus the #1571
``owned`` roles, on a THROWAWAY MySQL 8.4. Gated and guarded like
``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_*``, loopback only, never port
3306, scratch schemas and users dropped afterwards). All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,D103,F401,F811

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import migrate_decision_immutability as mi
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    owner_decisions as od,
    snapshots as sp,
)

from .test_activity_publisher_live import (
    cand as act_cand,
    row as act_row,
)
from .test_ddl_live_smoke import _exec, _offline, _rejected, applied, schemas, smoke
from .test_owner_decisions_live import (
    ER_SIGNAL,
    ER_TABLEACCESS_DENIED,
    Owned,
    _publish,
    _snap_request,
    owned,
)
from .test_snapshot_publisher_live import (
    World,
    cand as snap_cand,
    pos as snap_pos,
    world,
)

pytestmark = pytest.mark.integration


def _approve_batch(o: Owned, c: ap.ActivityCandidate) -> dict[str, str]:
    rep = o.record(
        od.OwnerDecisionRequest(
            owner_id=o.w.owner,
            action="approve",
            reviewed_sha256=c.candidate_sha256,
            source_kind=c.source_kind,
            candidate_epoch=c.policy_epoch,
            targets=tuple(od.OwnerTarget(c.revision_ref(r)) for r in c.rows),
        )
    )
    return {r.lineage_key: rep.decision_ids[c.revision_ref(r)] for r in c.rows}


def _publish_acts(w: World, c: ap.ActivityCandidate, approvals: dict[str, str]):
    conn = w.publisher()
    try:
        return ap.publish_activities(conn, c, approvals=approvals, database=w.s.core_db)
    finally:
        conn.close()


def test_subset_of_a_reviewed_batch_cannot_publish_alone(owned: Owned):
    o, w = owned, owned.w
    a = act_row(w, f"snaptrade:bind1:{w.account}:A", amount="-10")
    b = act_row(w, f"snaptrade:bind1:{w.account}:B", amount="-20")
    full = act_cand(w, [a, b], "batch:full")
    approvals = _approve_batch(o, full)
    subset = act_cand(w, [a], "batch:subset")
    assert subset.revision_ref(a) == full.revision_ref(a)
    before = w.count("ingest_receipts")
    with pytest.raises(ap.PublishRefused) as info:
        _publish_acts(w, subset, {a.lineage_key: approvals[a.lineage_key]})
    assert info.value.code == "approval_hash_mismatch"
    assert w.count("ingest_receipts") == before
    assert w.count("activities") == 0
    # the batch the owner reviewed publishes on the same rows
    assert _publish_acts(w, full, approvals).counts["created"] == 2


def test_snapshot_owner_row_with_another_review_hash_is_refused(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "3", "30")])
    other = snap_cand(w, [snap_pos(w.inst[0], "4", "40")])
    # an owner row naming c's ref but bound to another reviewed candidate
    req = _snap_request(o, c)
    forged = od.OwnerDecisionRequest(
        owner_id=req.owner_id,
        action=req.action,
        reviewed_sha256=other.candidate_sha256,
        source_kind=req.source_kind,
        candidate_epoch=req.candidate_epoch,
        targets=req.targets,
    )
    did = o.record(forged).decision_ids[c.candidate_ref]
    with pytest.raises(sp.PublishRefused) as info:
        _publish(o, c, did)
    assert info.value.code == "approval_hash_mismatch"
    good = o.record(_snap_request(o, c)).decision_ids[c.candidate_ref]
    assert _publish(o, c, good).generation_no == 1


def test_decisions_are_never_deleted_by_anyone(owned: Owned):
    o, w = owned, owned.w
    c = snap_cand(w, [snap_pos(w.inst[0], "5", "50")])
    o.record(_snap_request(o, c))
    o.record(_snap_request(o, c, "hold"))
    before = w.count("reconciliation_decisions")
    assert before >= 2
    # the administrator (and so the migrator) hits the trigger, row by row
    _rejected(w.admin(), "DELETE FROM reconciliation_decisions", None, ER_SIGNAL)
    _rejected(
        w.admin(),
        "DELETE FROM reconciliation_decisions WHERE decided_by = 'owner'"
        " AND outcome = 'deferred'",
        None,
        ER_SIGNAL,
    )
    for user in (o.reviewer, o.reconciler, o.control, w.pub):
        conn = o.conn(user)
        conn.autocommit(True)
        try:
            _rejected(
                conn,
                "DELETE FROM reconciliation_decisions",
                None,
                ER_TABLEACCESS_DENIED,
            )
        finally:
            conn.close()
    assert w.count("reconciliation_decisions") == before
    triggers = _exec(
        w.admin(),
        "SELECT ACTION_TIMING, EVENT_MANIPULATION FROM information_schema.TRIGGERS"
        " WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = %s",
        (mi.DELETE_TRIGGER,),
    ).fetchall()
    assert triggers == (("BEFORE", "DELETE"),)
