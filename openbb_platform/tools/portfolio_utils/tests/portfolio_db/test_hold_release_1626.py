"""Owner hold release, bound to the held ref and review hash (#1626, option b).

A hold is final for a candidate unless the owner releases it for the same ref
and the same reviewed hash. Synthetic data only, in-memory fakes.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: D103, S101, F401, F811

from __future__ import annotations

import uuid

import pytest
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    owner_decisions as od,
    snapshots as sp,
)

from . import (
    test_activity_publisher as tap,
    test_snapshot_publisher as tsp,
)
from .decision_fakes import (
    FakeConn as PersistConn,
    owner_row,
)
from .owner_decision_fakes import FakeOwnerConn
from .test_decision_persister import (
    OWNER as OWNER_P,
    REF,
    SHA as PSHA,
    key,
    persist,
    state,
)

OWNER = "00000000-0000-4000-8000-00000000000a"
SHA = "b" * 64
OTHER = "c" * 64
REF_A = "activity:" + "1" * 64
REF_B = "activity:" + "2" * 64


def req(action, sha=SHA, refs=(REF_A, REF_B), epoch=1):
    return od.OwnerDecisionRequest(
        owner_id=OWNER,
        action=action,
        reviewed_sha256=sha,
        source_kind="snaptrade",
        candidate_epoch=epoch,
        targets=tuple(od.OwnerTarget(r) for r in refs),
    )


@pytest.fixture
def conn() -> FakeOwnerConn:
    c = FakeOwnerConn()
    c.epochs[OWNER] = [1]
    return c


def rows(conn, outcome=None):
    return [
        r
        for r in conn.rows
        if r["decided_by"] == "owner" and outcome in (None, r["outcome"])
    ]


def record(conn, action, **kw):
    return od.record_owner_decision(conn, req(action, **kw), apply=True)


# ---- the owner decision path ---------------------------------------------------


def test_release_is_an_owner_row_bound_to_the_held_ref_and_hash(conn):
    record(conn, "hold")
    rep = record(conn, "release")
    assert rep.outcome == "released" and rep.counts["inserted"] == 2
    released = rows(conn, "released")
    assert {r["candidate_ref"] for r in released} == {REF_A, REF_B}
    assert {r["review"] for r in released} == {SHA}
    assert {r["discrepancy_class"] for r in released} == {od.CLASS_HOLD_RELEASED}


def test_release_without_a_prior_hold_is_refused(conn):
    with pytest.raises(od.OwnerDecisionRefused) as info:
        record(conn, "release")
    assert info.value.code == "no_owner_hold"
    assert conn.rows == [] and conn.commits == 0


def test_release_with_another_hash_is_refused(conn):
    record(conn, "hold")
    with pytest.raises(od.OwnerDecisionRefused) as info:
        record(conn, "release", sha=OTHER)
    assert info.value.code == "release_hash_mismatch"
    assert rows(conn, "released") == []


def test_release_must_cover_every_ref_or_nothing_is_written(conn):
    record(conn, "hold", refs=(REF_A,))
    with pytest.raises(od.OwnerDecisionRefused) as info:
        record(conn, "release")
    assert info.value.code == "no_owner_hold"
    assert rows(conn, "released") == []


def test_release_after_an_owner_rejection_is_refused(conn):
    record(conn, "hold")
    record(conn, "reject")
    with pytest.raises(od.OwnerDecisionRefused) as info:
        record(conn, "release")
    assert info.value.code == "owner_rejection"


def test_release_and_hold_are_idempotent(conn):
    record(conn, "hold")
    assert record(conn, "hold").counts == {"inserted": 0, "existing": 2}
    record(conn, "release")
    assert record(conn, "release").counts == {"inserted": 0, "existing": 2}
    assert len(rows(conn)) == 4


def test_approval_after_a_release_of_the_same_hash_is_written(conn):
    record(conn, "hold")
    with pytest.raises(od.OwnerDecisionRefused):
        record(conn, "approve")
    record(conn, "release")
    assert record(conn, "approve").counts["inserted"] == 2


def test_a_release_does_not_free_another_hash(conn):
    record(conn, "hold")
    record(conn, "hold", sha=OTHER)
    record(conn, "release")
    with pytest.raises(od.OwnerDecisionRefused) as info:
        record(conn, "approve", sha=OTHER)
    assert info.value.code == "owner_hold_or_rejection"


def test_releasing_b_while_a_is_held_never_frees_the_ref(conn):
    record(conn, "hold")  # A = SHA, never released
    record(conn, "hold", sha=OTHER)
    record(conn, "release", sha=OTHER)
    for sha in (OTHER, SHA, "d" * 64):
        with pytest.raises(od.OwnerDecisionRefused) as info:
            record(conn, "approve", sha=sha)
        assert info.value.code == "owner_hold_or_rejection"


def test_hold_again_after_a_release_holds_again(conn):
    record(conn, "hold")
    record(conn, "release")
    rep = record(conn, "hold")
    assert rep.counts["inserted"] == 2
    assert len(set(rep.decision_ids.values()) & {r["id"] for r in rows(conn)}) == 2
    with pytest.raises(od.OwnerDecisionRefused):
        record(conn, "approve")
    # and it can be released again, under a new row id
    assert record(conn, "release").counts["inserted"] == 2
    assert record(conn, "approve").counts["inserted"] == 2


def test_hold_state_counts_holds_and_releases_per_hash():
    held = [("deferred", "owner", SHA)]
    assert sp.owner_hold_blocks(held, SHA)
    released = held + [("released", "owner", SHA)]
    assert not sp.owner_hold_blocks(released, SHA)
    # once every held hash is released the ref is free for any hash
    assert not sp.owner_hold_blocks(released, OTHER)
    assert sp.owner_hold_blocks(released, None)
    again = released + [("deferred", "owner", SHA)]
    assert sp.owner_hold_blocks(again, SHA)
    # an automatic "release" never counts
    assert sp.owner_hold_blocks(held + [("released", "auto_policy", SHA)], SHA)
    # a hold of another hash blocks even when this hash is released
    mixed = released + [("deferred", "owner", OTHER)]
    assert sp.owner_hold_blocks(mixed, SHA)


def _h(sha):
    return ("deferred", "owner", sha)


def _r(sha):
    return ("released", "owner", sha)


def test_holds_of_two_hashes_both_released_free_the_ref():
    # review finding 1: hold A, release A, hold B, release B -> B publishes
    seq = [_h(SHA), _r(SHA), _h(OTHER), _r(OTHER)]
    assert not sp.owner_hold_blocks(seq, OTHER)
    assert not sp.owner_hold_blocks(seq, SHA)
    # a third hash never held is free too once every hold is released
    assert not sp.owner_hold_blocks(seq, "d" * 64)


def test_an_unreleased_hold_of_another_hash_still_blocks():
    # A held and unreleased, B held and released -> B is still blocked
    seq = [_h(SHA), _h(OTHER), _r(OTHER)]
    assert sp.owner_hold_blocks(seq, OTHER)
    assert sp.owner_hold_blocks(seq, SHA)
    # and a candidate whose own hash was never held is blocked as well
    assert sp.owner_hold_blocks(seq, "d" * 64)


def test_releasing_one_hash_never_frees_another():
    assert sp.owner_hold_blocks([_h(OTHER), _r(SHA)], OTHER)
    assert sp.owner_hold_blocks([_h(SHA), _h(OTHER), _r(SHA)], OTHER)
    assert sp.owner_hold_blocks([_h(OTHER), _r(SHA), _r(SHA)], SHA)


def test_owner_path_frees_b_after_both_hashes_are_held_and_released(conn):
    record(conn, "hold")
    record(conn, "release")
    record(conn, "hold", sha=OTHER)
    with pytest.raises(od.OwnerDecisionRefused):
        record(conn, "approve", sha=OTHER)
    record(conn, "release", sha=OTHER)
    assert record(conn, "approve", sha=OTHER).counts["inserted"] == 2


def test_snapshot_publishes_after_holds_of_two_hashes_are_released():
    conn = tsp.FakeConn()
    conn.seed_epoch(tsp.OWNER, 1)
    c = tsp.cand()
    did = _snap_seed(conn, c, "accepted", c.candidate_sha256)
    _snap_seed(conn, c, "deferred", OTHER)
    _snap_seed(conn, c, "released", OTHER)
    _snap_seed(conn, c, "deferred", c.candidate_sha256)
    with pytest.raises(sp.PublishRefused):
        sp.publish_snapshot(conn, c, approval_ref=did)
    _snap_seed(conn, c, "released", c.candidate_sha256)
    assert sp.publish_snapshot(conn, c, approval_ref=did).generation_no == 1


def test_persister_hands_over_after_holds_of_two_hashes_are_released(state):
    ref = REF[key("C")]
    owner_row(state, OWNER_P, str(uuid.UUID(int=81)), ref, "deferred", review=OTHER)
    owner_row(state, OWNER_P, str(uuid.UUID(int=82)), ref, "released", review=OTHER)
    owner_row(state, OWNER_P, str(uuid.UUID(int=83)), ref, "deferred", review=PSHA)
    owner_row(state, OWNER_P, str(uuid.UUID(int=84)), ref, "accepted", review=PSHA)
    assert persist(PersistConn(state), apply=True).statuses[key("C")] == (
        "owner_pending"
    )
    owner_row(state, OWNER_P, str(uuid.UUID(int=85)), ref, "released", review=PSHA)
    rep = persist(PersistConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_accepted"


# ---- the publishers -----------------------------------------------------------


def _snap_seed(conn, c, outcome, review):
    did = str(uuid.uuid4())
    conn.seed_decision(tsp.OWNER, did, c.candidate_ref, 1, outcome)
    conn.review[did] = review
    return did


def test_snapshot_publishes_after_the_owner_releases_its_hold():
    conn = tsp.FakeConn()
    conn.seed_epoch(tsp.OWNER, 1)
    c = tsp.cand()
    did = _snap_seed(conn, c, "accepted", c.candidate_sha256)
    _snap_seed(conn, c, "deferred", c.candidate_sha256)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "approval_overridden"
    _snap_seed(conn, c, "released", c.candidate_sha256)
    assert sp.publish_snapshot(conn, c, approval_ref=did).generation_no == 1


def test_snapshot_release_of_another_hash_does_not_free_it():
    conn = tsp.FakeConn()
    conn.seed_epoch(tsp.OWNER, 1)
    c = tsp.cand()
    did = _snap_seed(conn, c, "accepted", c.candidate_sha256)
    _snap_seed(conn, c, "deferred", c.candidate_sha256)
    _snap_seed(conn, c, "deferred", OTHER)
    _snap_seed(conn, c, "released", OTHER)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "approval_overridden"


THIRD = "d" * 64


@pytest.mark.parametrize("released", [None, "candidate", THIRD])
def test_snapshot_unreleased_hold_of_a_blocks_whatever_else_is_released(released):
    """While A's hold is unreleased, releasing B or any other hash never frees."""
    conn = tsp.FakeConn()
    conn.seed_epoch(tsp.OWNER, 1)
    c = tsp.cand()  # B = c.candidate_sha256; A = OTHER
    did = _snap_seed(conn, c, "accepted", c.candidate_sha256)
    _snap_seed(conn, c, "deferred", OTHER)
    if released == "candidate":
        _snap_seed(conn, c, "deferred", c.candidate_sha256)
        _snap_seed(conn, c, "released", c.candidate_sha256)
    elif released is not None:
        _snap_seed(conn, c, "deferred", released)
        _snap_seed(conn, c, "released", released)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=did)
    assert info.value.code == "approval_overridden"


def test_snapshot_never_held_b_still_needs_an_approval_bound_to_b():
    """Owner 2026-12-18: A's released hold does not block B, but B publishes
    only on an owner approval bound to B's own hash.
    """
    conn = tsp.FakeConn()
    conn.seed_epoch(tsp.OWNER, 1)
    c = tsp.cand()
    a_ok = _snap_seed(conn, c, "accepted", OTHER)  # approval given to A
    _snap_seed(conn, c, "deferred", OTHER)
    _snap_seed(conn, c, "released", OTHER)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=a_ok)
    assert info.value.code == "approval_hash_mismatch"
    rel = [d for d, r in conn.review.items() if r == OTHER][-1]
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=rel)
    assert info.value.code == "approval_not_accepted"
    b_ok = _snap_seed(conn, c, "accepted", c.candidate_sha256)
    assert sp.publish_snapshot(conn, c, approval_ref=b_ok).generation_no == 1


def test_activity_never_held_b_still_needs_an_approval_bound_to_b():
    conn = tap.FakeConn()
    conn.seed_epoch(tap.OWNER, 1)
    c = tap.cand([tap.row(tap.KEY_A)])
    _act_seed(conn, c, "deferred", OTHER)
    _act_seed(conn, c, "released", OTHER)
    a_ok = {}
    for r in c.rows:
        did = str(uuid.uuid4())
        conn.seed_decision(
            tap.OWNER,
            did,
            c.revision_ref(r),
            1,
            outcome="accepted",
            decided_by="owner",
            review=OTHER,
        )
        a_ok[r.lineage_key] = did
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=a_ok)
    assert info.value.code == "approval_hash_mismatch"
    approvals = tap.approve(conn, c, outcome="accepted")
    assert ap.publish_activities(conn, c, approvals=approvals).outcome


@pytest.mark.parametrize("released", ["candidate", THIRD])
def test_activity_unreleased_hold_of_a_blocks_whatever_else_is_released(released):
    conn = tap.FakeConn()
    conn.seed_epoch(tap.OWNER, 1)
    c = tap.cand([tap.row(tap.KEY_A)])
    approvals = tap.approve(conn, c, outcome="accepted")
    _act_seed(conn, c, "deferred", OTHER)
    sha = c.candidate_sha256 if released == "candidate" else released
    _act_seed(conn, c, "deferred", sha)
    _act_seed(conn, c, "released", sha)
    with pytest.raises(ap.PublishRefused) as info:
        ap.publish_activities(conn, c, approvals=approvals)
    assert info.value.code == "approval_overridden"


def test_a_release_row_is_never_an_approval():
    conn = tsp.FakeConn()
    conn.seed_epoch(tsp.OWNER, 1)
    c = tsp.cand()
    _snap_seed(conn, c, "deferred", c.candidate_sha256)
    rel = _snap_seed(conn, c, "released", c.candidate_sha256)
    with pytest.raises(sp.PublishRefused) as info:
        sp.publish_snapshot(conn, c, approval_ref=rel)
    assert info.value.code == "approval_not_accepted"


def _act_seed(conn, c, outcome, review):
    for r in c.rows:
        conn.seed_decision(
            tap.OWNER,
            str(uuid.uuid4()),
            c.revision_ref(r),
            1,
            outcome=outcome,
            decided_by="owner",
            review=review,
        )


@pytest.mark.parametrize(
    ("release_hash", "ok"), [("same", True), ("other", False)], ids=["same", "other"]
)
def test_activity_batch_publishes_only_after_a_release_of_its_hash(release_hash, ok):
    conn = tap.FakeConn()
    conn.seed_epoch(tap.OWNER, 1)
    c = tap.cand([tap.row(tap.KEY_A)])
    approvals = tap.approve(conn, c, outcome="accepted")
    _act_seed(conn, c, "deferred", c.candidate_sha256)
    with pytest.raises(ap.PublishRefused):
        ap.publish_activities(conn, c, approvals=approvals)
    _act_seed(
        conn, c, "released", c.candidate_sha256 if release_hash == "same" else OTHER
    )
    if ok:
        assert ap.publish_activities(conn, c, approvals=approvals).outcome
    else:
        with pytest.raises(ap.PublishRefused) as info:
            ap.publish_activities(conn, c, approvals=approvals)
        assert info.value.code == "approval_overridden"


# ---- the persister (#1606) hands over the approval once the hold is released ----


def test_persister_returns_the_approval_after_a_release(state):
    ref = REF[key("C")]
    owner_row(state, OWNER_P, str(uuid.UUID(int=91)), ref, "deferred", review=PSHA)
    owner_row(state, OWNER_P, str(uuid.UUID(int=92)), ref, "accepted", review=PSHA)
    rep = persist(PersistConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_pending"
    owner_row(state, OWNER_P, str(uuid.UUID(int=93)), ref, "released", review=PSHA)
    rep = persist(PersistConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_accepted"
    assert rep.approvals[key("C")] == str(uuid.UUID(int=92))


def test_persister_ignores_a_release_of_another_hash(state):
    ref = REF[key("C")]
    owner_row(state, OWNER_P, str(uuid.UUID(int=97)), ref, "deferred", review=PSHA)
    owner_row(state, OWNER_P, str(uuid.UUID(int=94)), ref, "deferred", review=OTHER)
    owner_row(state, OWNER_P, str(uuid.UUID(int=95)), ref, "released", review=OTHER)
    owner_row(state, OWNER_P, str(uuid.UUID(int=96)), ref, "accepted", review=PSHA)
    rep = persist(PersistConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_pending"


def test_persister_unreleased_hold_of_a_ignores_a_release_of_b(state):
    ref = REF[key("C")]
    owner_row(state, OWNER_P, str(uuid.UUID(int=71)), ref, "deferred", review=OTHER)
    owner_row(state, OWNER_P, str(uuid.UUID(int=72)), ref, "deferred", review=PSHA)
    owner_row(state, OWNER_P, str(uuid.UUID(int=73)), ref, "released", review=PSHA)
    owner_row(state, OWNER_P, str(uuid.UUID(int=74)), ref, "accepted", review=PSHA)
    rep = persist(PersistConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_pending"
