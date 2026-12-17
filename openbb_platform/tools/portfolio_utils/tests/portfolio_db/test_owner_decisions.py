"""Owner decisions on API sync batches: owner-only path, immutable binding (#1571).

Synthetic data only; the database is the in-memory :mod:`owner_decision_fakes`.
"""

# ruff: noqa: D103, S101

from __future__ import annotations

import logging

import pytest
from portfolio_utils.portfolio_db.publish import owner_decisions as od

from .owner_decision_fakes import FakeOwnerConn

OWNER = "00000000-0000-4000-8000-00000000000a"
SHA = "b" * 64
REF_A = "activity:" + "1" * 64
REF_B = "activity:" + "2" * 64
SNAP = "snapshot:" + SHA


def req(action="approve", targets=None, epoch=1, sha=SHA, **kw):
    targets = (
        (od.OwnerTarget(REF_A), od.OwnerTarget(REF_B)) if targets is None else targets
    )
    base = dict(
        owner_id=OWNER,
        action=action,
        reviewed_sha256=sha,
        source_kind="snaptrade",
        candidate_epoch=epoch,
        targets=tuple(targets),
    )
    base.update(kw)
    return od.OwnerDecisionRequest(**base)


@pytest.fixture
def conn() -> FakeOwnerConn:
    c = FakeOwnerConn()
    c.epochs[OWNER] = [1]
    return c


def owner_rows(conn: FakeOwnerConn) -> list[dict]:
    return [r for r in conn.rows if r["decided_by"] == "owner"]


def test_approve_writes_one_owner_row_per_ref_bound_to_the_reviewed_hash(conn):
    rep = od.record_owner_decision(conn, req(), apply=True)
    assert rep.applied and rep.outcome == "accepted"
    assert rep.counts == {"inserted": 2, "existing": 0}
    rows = owner_rows(conn)
    assert {r["candidate_ref"] for r in rows} == {REF_A, REF_B}
    assert all(r["review"] == SHA for r in rows)
    assert all(r["policy_epoch"] == 1 for r in rows)
    assert all(r["outcome"] == "accepted" for r in rows)
    assert conn.commits == 1


def test_dry_run_writes_nothing(conn):
    rep = od.record_owner_decision(conn, req())
    assert not rep.applied
    assert conn.rows == [] and conn.rollbacks == 1 and conn.commits == 0


@pytest.mark.parametrize(
    ("action", "outcome", "klass"),
    [
        ("hold", "deferred", "approval_required"),
        ("reject", "rejected", "owner_rejected"),
    ],
)
def test_hold_and_reject_are_owner_rows_with_their_own_class(
    conn, action, outcome, klass
):
    od.record_owner_decision(conn, req(action), apply=True)
    rows = owner_rows(conn)
    assert {r["outcome"] for r in rows} == {outcome}
    assert {r["discrepancy_class"] for r in rows} == {klass}


def test_rejecting_a_cancelled_row_never_reads_as_a_source_cancellation(conn):
    # an accepted row may carry cancelled_at_source; a rejection never does, so
    # the activity publisher cannot read it as a cancellation to publish
    t = (od.OwnerTarget(REF_A, cancelled=True),)
    od.record_owner_decision(conn, req("reject", targets=t), apply=True)
    assert owner_rows(conn)[0]["discrepancy_class"] == "owner_rejected"


def test_approving_a_cancelled_row_names_the_cancellation(conn):
    t = (od.OwnerTarget(REF_A, cancelled=True),)
    od.record_owner_decision(conn, req(targets=t), apply=True)
    assert owner_rows(conn)[0]["discrepancy_class"] == "cancelled_at_source"


def test_resubmitting_the_same_approval_is_idempotent(conn):
    od.record_owner_decision(conn, req(), apply=True)
    rep = od.record_owner_decision(conn, req(), apply=True)
    assert rep.counts == {"inserted": 0, "existing": 2}
    assert len(owner_rows(conn)) == 2


def test_row_id_binds_owner_ref_hash_outcome_and_epoch():
    base = od.owner_row_id(OWNER, REF_A, SHA, "accepted", 1)
    assert base == od.owner_row_id(OWNER, REF_A, SHA, "accepted", 1)
    for other in (
        od.owner_row_id(OWNER, REF_B, SHA, "accepted", 1),
        od.owner_row_id(OWNER, REF_A, "c" * 64, "accepted", 1),
        od.owner_row_id(OWNER, REF_A, SHA, "deferred", 1),
        od.owner_row_id(OWNER, REF_A, SHA, "accepted", 2),
    ):
        assert other != base


def test_stale_candidate_epoch_is_refused_before_any_write(conn):
    conn.epochs[OWNER] = [1, 2]  # scope or mapping changed since staging
    with pytest.raises(od.OwnerDecisionRefused) as info:
        od.record_owner_decision(conn, req(epoch=1), apply=True)
    assert info.value.code == "policy_epoch_changed"
    assert conn.rows == [] and conn.commits == 0


def test_no_policy_epoch_is_refused(conn):
    conn.epochs.clear()
    with pytest.raises(od.OwnerDecisionRefused) as info:
        od.record_owner_decision(conn, req(), apply=True)
    assert info.value.code == "no_policy_epoch"


@pytest.mark.parametrize("prior", ["deferred", "rejected"])
def test_approval_after_an_owner_hold_or_rejection_is_refused(conn, prior):
    conn.seed(OWNER, REF_B, prior, "owner")
    with pytest.raises(od.OwnerDecisionRefused) as info:
        od.record_owner_decision(conn, req(), apply=True)
    assert info.value.code == "owner_hold_or_rejection"
    assert len(owner_rows(conn)) == 1  # nothing added, not even for REF_A


def test_owner_approval_may_release_an_automatic_hold(conn):
    conn.seed(OWNER, REF_A, "deferred", "auto_policy")
    rep = od.record_owner_decision(conn, req(), apply=True)
    assert rep.counts["inserted"] == 2


def test_hold_after_an_approval_is_recorded_and_wins(conn):
    od.record_owner_decision(conn, req(), apply=True)
    od.record_owner_decision(conn, req("hold"), apply=True)
    assert sorted(r["outcome"] for r in owner_rows(conn)) == [
        "accepted",
        "accepted",
        "deferred",
        "deferred",
    ]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"action": "publish"}, "unknown_action"),
        ({"sha": "B" * 64}, "invalid_hash"),
        ({"sha": "b" * 63}, "invalid_hash"),
        ({"targets": ()}, "no_targets"),
        ({"targets": (od.OwnerTarget("activity:xyz"),)}, "invalid_ref"),
        ({"targets": (od.OwnerTarget("other:" + "1" * 64),)}, "invalid_ref"),
        (
            {"targets": (od.OwnerTarget(REF_A), od.OwnerTarget(REF_A))},
            "duplicate_ref",
        ),
        ({"source_kind": "csv_legacy"}, "unsupported_source"),
        ({"owner_id": ""}, "invalid_owner"),
    ],
)
def test_bad_requests_are_refused_before_any_sql(conn, change, code):
    with pytest.raises(od.OwnerDecisionRefused) as info:
        od.record_owner_decision(conn, req(**change), apply=True)
    assert info.value.code == code
    assert conn.log == []


@pytest.mark.parametrize("database", sorted(od.REFUSED_DATABASES))
def test_refused_databases(database):
    with pytest.raises(od.OwnerDecisionRefused):
        od.record_owner_decision(FakeOwnerConn(database), req(), database=database)


def test_connected_database_must_match(conn):
    conn.database = "somewhere_else"
    with pytest.raises(od.OwnerDecisionRefused) as info:
        od.record_owner_decision(conn, req(), apply=True)
    assert info.value.code == "database_mismatch"


def test_racing_duplicate_resolves_to_existing(conn):
    rid = od.owner_row_id(OWNER, REF_A, SHA, "accepted", 1)
    conn.race_once.add(rid)
    rep = od.record_owner_decision(conn, req(), apply=True)
    assert rep.counts == {"inserted": 1, "existing": 1}


def test_db_error_rolls_back_and_names_the_class_only(conn, caplog):
    conn.fail_on = "INSERT INTO"
    with caplog.at_level(logging.INFO, logger=od.logger.name), pytest.raises(
        od.OwnerDecisionFailed
    ) as info:
        od.record_owner_decision(conn, req(), apply=True)
    assert str(info.value) == "FakeDbError"
    assert conn.rows == [] and conn.rollbacks >= 1
    text = caplog.text + repr(info.value)
    assert REF_A not in text and SHA not in text


def test_report_hides_refs_and_ids_from_repr(conn):
    rep = od.record_owner_decision(conn, req(), apply=True)
    assert REF_A not in repr(rep) and SHA not in repr(rep)
    assert set(rep.decision_ids) == {REF_A, REF_B}


def test_owner_state_reads_every_row_for_the_refs(conn):
    conn.seed(OWNER, REF_A, "deferred", "auto_policy")
    od.record_owner_decision(conn, req(targets=(od.OwnerTarget(REF_B),)), apply=True)
    commits = conn.commits
    state = od.read_decision_state(conn, OWNER, [REF_A, REF_B, SNAP])
    assert state.epoch == 1
    assert [(d.outcome, d.decided_by) for d in state.rows[REF_A]] == [
        ("deferred", "auto_policy")
    ]
    assert [
        (d.outcome, d.decided_by, d.reviewed_sha256) for d in state.rows[REF_B]
    ] == [("accepted", "owner", SHA)]
    assert state.rows[SNAP] == ()
    assert conn.commits == commits and conn.pending == []


def test_insert_names_the_review_column_and_the_owner():
    assert od.REVIEW_COLUMN in od.INSERT_COLUMNS
    assert "decided_by" in od.INSERT_COLUMNS


def test_connect_owner_reviewer_uses_its_own_env_prefix():
    seen = {}

    class Conn:
        def autocommit(self, flag):
            seen["autocommit"] = flag

    def connect(database, env_prefix):
        seen["db"], seen["prefix"] = database, env_prefix
        return Conn()

    od.connect_owner_reviewer(connect=connect)
    assert seen == {
        "db": "openbb_portfolio",
        "prefix": "PDP_OWNER_REVIEW_DB_",
        "autocommit": False,
    }
    with pytest.raises(od.OwnerDecisionRefused):
        od.connect_owner_reviewer("openbb_fmp_cache_test", connect=connect)


def test_deadlock_between_racing_identical_decisions_is_retried(conn):
    conn.deadlock_once = True
    rep = od.record_owner_decision(conn, req(), apply=True)
    assert rep.counts == {"inserted": 2, "existing": 0}
    assert conn.commits == 1
