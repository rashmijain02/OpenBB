"""FS-027 decision persister keyed by publisher revision_ref (#1606). Offline, synthetic."""

# pylint: disable=redefined-outer-name,too-many-lines
# ruff: noqa: S101, D103

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db import (
    migrate_compat as mc,
    migrate_publication as mp,
)
from portfolio_utils.portfolio_db.publish import (
    activities as ap,
    decisions as dp,
    snapshots as sp,
)
from portfolio_utils.portfolio_db.reconciliation import (
    OwnerDecision,
    reconcile_activities,
    reconcile_positions,
)
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from .decision_fakes import FakeConn, State, owner_row, policy
from .reconcile_helpers import ACCT, AFTER, CUT, act, pos, snap, table

OWNER = str(uuid.UUID(int=1))
ACCOUNT = str(uuid.UUID(int=2))
POLICY = str(uuid.UUID(int=3))
CPOLICY = str(uuid.UUID(int=4))
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
T0 = datetime(2026, 6, 15, 20, 0, tzinfo=timezone.utc)
AUTO = {(ACCT, "activities"), (ACCT, "positions")}


def key(name: str) -> str:
    return f"snaptrade:bind1:{ACCT}:{name}"


def val(x: str) -> Amount:
    return Amount(FieldState.VALUE, Decimal(x))


def row(name: str, amount: str, **kw) -> ap.ActivityRevisionRow:
    base = {
        "lineage_key": key(name),
        "activity_class": "dividend",
        "trade_date": AFTER,
        "original_type": "DIV",
        "currency": "USD",
        "valid_as_of": T0,
        "amount": val(amount),
    }
    base.update(kw)
    return ap.ActivityRevisionRow(**base)


def fix(prev: ap.ActivityRevisionRow, **kw) -> ap.ActivityRevisionRow:
    return replace(prev, supersedes_content_sha256=prev.content_sha256, **kw)


def ev(name: str, cash: str, **kw):
    return act("snaptrade", f"{ACCT}:{name}", AFTER, cash=cash, **kw)


A1, B1, C1 = row("A", "10"), row("B", "20"), row("C", "30")
A2 = fix(A1, lifecycle="cancelled")
B2 = fix(B1, amount=val("25"))
RUN1 = [ev("A", "10"), ev("B", "20"), ev("C", "30", flags=("source_flagged",))]
RUN2 = RUN1 + [
    ev("A", "10", revision=2, status="cancelled"),
    ev("B", "25", revision=2),
]


def engine(evidence=RUN2):
    return reconcile_activities(evidence, table(cutover=CUT), auto_approved=AUTO)


def cand(rows=(A2, B2, C1), epoch=1) -> ap.ActivityCandidate:
    return ap.ActivityCandidate(
        owner_id=OWNER,
        account_id=ACCOUNT,
        source_kind="snaptrade",
        valid_as_of=T0,
        observed_at=T0 + timedelta(minutes=1),
        adapter_version="snaptrade-adapter/1",
        normalizer_version="snaptrade-normalize/1",
        source_ref="batch:2",
        policy_epoch=epoch,
        rows=tuple(rows),
    )


C = cand()
REF = {r.lineage_key: C.revision_ref(r) for r in C.rows}
SHA = C.candidate_sha256
OTHER_SHA = "f" * 64  # another reviewed batch sharing the ref


@pytest.fixture
def state() -> State:
    s = State(epochs={OWNER: [1]})
    policy(s, OWNER, POLICY)
    policy(s, OWNER, CPOLICY, mode=dp.CANCEL_MODE)
    return s


def persist(conn, candidate=None, evidence=RUN2, result=None, **kw):
    kw.setdefault("source_account_id", ACCT)
    kw.setdefault("approval_policy_id", POLICY)
    kw.setdefault("cancellation_policy_id", CPOLICY)
    kw.setdefault("now", lambda: NOW)
    return dp.persist_activity_decisions(
        conn,
        engine(evidence) if result is None else result,
        evidence,
        C if candidate is None else candidate,
        **kw,
    )


def rows(s: State) -> dict[str, dict]:
    return {d["candidate_ref"]: d for d in s.decisions.values()}


# ---- dry run, apply, idempotency ---------------------------------------------


def test_dry_run_is_the_default_and_writes_nothing(state):
    conn = FakeConn(state)
    rep = persist(conn)
    assert rep.applied is False and rep.counts["inserted"] == 3
    assert state.decisions == {} and conn.commits == 0
    assert dp.SQL_INSERT in conn.log and conn.rollbacks >= 1


def test_apply_writes_engine_decisions_under_derived_refs(state):
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    got = rows(conn.committed)
    assert set(got) == set(REF.values())
    a, b, c = got[REF[key("A")]], got[REF[key("B")]], got[REF[key("C")]]
    assert (a["outcome"], a["discrepancy_class"], a["approval_policy_id"]) == (
        "rejected",
        "cancelled_at_source",
        CPOLICY,
    )
    assert (b["outcome"], b["approval_policy_id"]) == ("accepted", POLICY)
    assert (c["outcome"], c["approval_policy_id"]) == ("deferred", None)
    for d in got.values():
        assert d["decided_by"] == "auto_policy" and d["policy_epoch"] == 1
        assert d["compared_source_kind"] == "snaptrade" and d["owner_id"] == OWNER
    # keyed like the publisher takes them; the held row has no approval
    assert rep.approvals == {key("A"): a["id"], key("B"): b["id"]}
    assert rep.statuses[key("C")] == "held"
    assert key("A") not in repr(rep)


def test_rerun_writes_nothing_and_returns_the_same_approvals(state):
    conn = FakeConn(state)
    first = persist(conn, apply=True)
    later = persist(conn, apply=True, now=lambda: NOW.replace(hour=23))
    assert later.counts["inserted"] == 0 and later.counts["existing"] == 3
    assert later.approvals == first.approvals
    assert len(conn.committed.decisions) == 3


def test_row_ids_are_deterministic_across_databases(state):
    other = State(epochs={OWNER: [1]})
    policy(other, OWNER, POLICY)
    policy(other, OWNER, CPOLICY, mode=dp.CANCEL_MODE)
    a, b = FakeConn(state), FakeConn(other)
    ra = persist(a, apply=True)
    rb = persist(b, apply=True, now=lambda: NOW.replace(year=2027))
    assert ra.approvals == rb.approvals
    assert sorted(a.committed.decisions) == sorted(b.committed.decisions)


def test_id_depends_on_epoch_and_revision_ref():
    d = engine().decisions[0]
    x, y = REF[key("A")], REF[key("B")]
    base = dp.decision_row_id(OWNER, x, d, 1, POLICY, "snaptrade")
    assert base == dp.decision_row_id(OWNER, x, d, 1, POLICY, "snaptrade")
    assert base != dp.decision_row_id(OWNER, y, d, 1, POLICY, "snaptrade")
    assert base != dp.decision_row_id(OWNER, x, d, 2, POLICY, "snaptrade")
    uuid.UUID(base)


# ---- hostile bindings (the ref is derived and checked, never supplied) ------------


def test_old_revision_acceptance_cannot_approve_the_correction(state):
    """Engine output for B#r1 bound to the B#r2 row: refused."""
    _refused("revision_mismatch", FakeConn(state), candidate=cand([B2]), evidence=RUN1)


def test_correction_with_other_content_than_the_engine_saw_is_refused(state):
    wrong = fix(B1, amount=val("26"))
    _refused("content_mismatch", FakeConn(state), candidate=cand([wrong]))


def test_cancellation_bound_to_another_lineage_is_refused(state):
    stolen = replace(A2, lineage_key=key("B"))
    _refused("content_mismatch", FakeConn(state), candidate=cand([stolen]))


def test_wrong_source_account_is_refused(state):
    _refused("account_mismatch", FakeConn(state), source_account_id="acct-0002")


def test_evidence_of_another_account_under_the_same_key_is_refused(state):
    """The decision is for our account, the evidence handed in is not."""
    moved = [e for e in RUN2 if "B#r2" not in e.evidence_id] + [
        ev("B", "25", revision=2, account="acct-0002")
    ]
    _refused(
        "account_mismatch",
        FakeConn(state),
        candidate=cand([B2]),
        evidence=moved,
        result=engine(),
    )


def test_cancelled_row_cannot_ride_an_active_decision(state):
    """Same lineage, amount and date; only the lifecycle differs."""
    _refused(
        "content_mismatch",
        FakeConn(state),
        candidate=cand([fix(B2, lifecycle="cancelled")]),
    )


def test_decision_of_another_account_is_refused(state):
    res = engine()
    moved = replace(
        res,
        decisions=tuple(replace(d, account_id="acct-0002") for d in res.decisions),
    )
    _refused("account_mismatch", FakeConn(state), result=moved)


def test_unknown_lineage_or_missing_decision_is_refused(state):
    _refused("evidence_missing", FakeConn(state), candidate=cand([row("Z", "1")]))
    _refused("evidence_missing", FakeConn(state), candidate=cand([B1]), evidence=[])
    res = engine()
    gone = replace(res, decisions=())
    _refused("decision_missing", FakeConn(state), result=gone)


def test_lineage_fact_key_drops_only_the_binding_segment():
    assert dp.lineage_fact_key("snaptrade:b:acct:id:x") == "snaptrade:acct:id:x"
    for bad in ("snaptrade:x", "snaptrade::x", "", None):
        with pytest.raises(dp.PersistRefused):
            dp.lineage_fact_key(bad)


# ---- cancellations are not tolerance matches (D4) ---------------------------------


def test_cancellation_without_its_own_policy_is_owner_pending(state):
    conn = FakeConn(state)
    rep = persist(conn, apply=True, cancellation_policy_id=None)
    assert rep.statuses[key("A")] == "owner_pending"
    assert key("A") not in rep.approvals
    assert REF[key("A")] not in rows(conn.committed)


def test_tolerance_policy_cannot_stand_in_for_the_cancellation_policy(state):
    _refused("approval_policy_invalid", FakeConn(state), cancellation_policy_id=POLICY)


def test_owner_acceptance_of_the_cancellation_is_the_approval(state):
    mine = str(uuid.UUID(int=20))
    owner_row(state, OWNER, mine, REF[key("A")], "accepted", klass="none", review=SHA)
    rep = persist(FakeConn(state), apply=True, cancellation_policy_id=None)
    assert rep.approvals[key("A")] == mine


# ---- owner decisions and holds win -------------------------------------------


def test_owner_rejection_is_kept_and_never_becomes_accepted(state):
    rejected = str(uuid.UUID(int=10))
    owner_row(state, OWNER, rejected, REF[key("B")], "rejected")
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    assert rep.statuses[key("B")] == "owner_rejected"
    assert key("B") not in rep.approvals
    b = [
        d
        for d in conn.committed.decisions.values()
        if d["candidate_ref"] == REF[key("B")]
    ]
    assert [d["id"] for d in b] == [rejected]


def test_owner_acceptance_is_never_overwritten_by_an_engine_run(state):
    mine = str(uuid.UUID(int=11))
    owner_row(state, OWNER, mine, REF[key("C")], "accepted", klass="none", review=SHA)
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    assert rep.approvals[key("C")] == mine
    assert rep.statuses[key("C")] == "owner_accepted"
    c = [
        d
        for d in conn.committed.decisions.values()
        if d["candidate_ref"] == REF[key("C")]
    ]
    assert len(c) == 1


# ---- owner approvals are bound to the reviewed batch hash (#1626) -------------


def test_owner_acceptance_of_another_batch_is_not_an_approval(state):
    other = str(uuid.UUID(int=30))
    owner_row(state, OWNER, other, REF[key("C")], "accepted", review=OTHER_SHA)
    rep = persist(FakeConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_pending"
    assert key("C") not in rep.approvals


def test_owner_acceptance_without_a_review_hash_is_not_an_approval(state):
    owner_row(state, OWNER, str(uuid.UUID(int=31)), REF[key("C")], "accepted")
    rep = persist(FakeConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_pending"
    assert key("C") not in rep.approvals


def test_matching_owner_acceptance_wins_over_a_lower_id_for_another_batch(state):
    lower, mine = str(uuid.UUID(int=32)), str(uuid.UUID(int=33))
    owner_row(state, OWNER, lower, REF[key("C")], "accepted", review=OTHER_SHA)
    owner_row(state, OWNER, mine, REF[key("C")], "accepted", review=SHA)
    assert lower < mine
    rep = persist(FakeConn(state), apply=True)
    assert rep.statuses[key("C")] == "owner_accepted"
    assert rep.approvals[key("C")] == mine


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("deferred", "owner_pending"), ("rejected", "owner_rejected")],
)
def test_owner_hold_or_rejection_of_another_batch_still_blocks(state, outcome, status):
    owner_row(state, OWNER, str(uuid.UUID(int=34)), REF[key("C")], outcome)
    owner_row(
        state, OWNER, str(uuid.UUID(int=35)), REF[key("C")], "accepted", review=SHA
    )
    rep = persist(FakeConn(state), apply=True)
    assert rep.statuses[key("C")] == status
    assert key("C") not in rep.approvals


def test_owner_acceptance_from_an_old_epoch_does_not_approve(state):
    owner_row(
        state,
        OWNER,
        str(uuid.UUID(int=12)),
        REF[key("B")],
        "accepted",
        epoch=0,
        review=SHA,
    )
    rep = persist(FakeConn(state), apply=True)
    assert rep.statuses[key("B")] == "owner_pending"
    assert key("B") not in rep.approvals


def test_held_ref_is_never_auto_accepted_later(state):
    held = str(uuid.UUID(int=13))
    owner_row(state, OWNER, held, REF[key("B")], "deferred", decided_by="auto_policy")
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    assert rep.statuses[key("B")] == "held" and key("B") not in rep.approvals
    b = [
        d
        for d in conn.committed.decisions.values()
        if d["candidate_ref"] == REF[key("B")]
    ]
    assert [d["outcome"] for d in b] == ["deferred"]


def test_engine_owner_decision_is_never_forged_as_an_owner_row(state):
    e = ev("D", "5")
    od = OwnerDecision("od-1", e.evidence_id, e.content_hash, "accept")
    res = reconcile_activities([e], table(), owner_decisions=[od])
    assert res.decisions[0].decided_by == "owner"
    conn = FakeConn(state)
    rep = persist(conn, cand([row("D", "5")]), [e], res, apply=True)
    assert rep.statuses[key("D")] == "owner_pending"
    assert rep.approvals == {} and conn.committed.decisions == {}


def test_attached_only_acceptance_is_not_published_or_written(state):
    c = act("csv_import", "E", AFTER, cash="7")
    a = ev("E", "7")
    res = reconcile_activities([c, a], table(), auto_approved=AUTO)
    d = next(x for x in res.decisions if x.candidate_ref == a.evidence_id)
    assert d.outcome == "accepted"
    conn = FakeConn(state)
    rep = persist(conn, cand([row("E", "7")]), [c, a], res, apply=True)
    assert rep.statuses[key("E")] == "not_publishable"
    assert rep.approvals == {} and conn.committed.decisions == {}


# ---- refusals -----------------------------------------------------------------


def _refused(code, conn, **kw):
    with pytest.raises(dp.PersistRefused) as info:
        persist(conn, apply=True, **kw)
    assert info.value.code == code
    assert conn.committed.decisions == {} or code == "decision_conflict"


@pytest.mark.parametrize("name", ["B", "C"])  # an acceptance and a held row
def test_auto_row_without_tolerance_is_refused_before_the_database(state, name):
    """#1645: the trigger would refuse it (1644); the persister refuses first."""
    base = engine()
    fact = dp.lineage_fact_key(key(name))
    target = next(d for d in base.decisions if d.candidate_ref.startswith(fact))
    bare = replace(
        base,
        decisions=tuple(
            replace(d, tolerance=()) if d is target else d for d in base.decisions
        ),
    )
    conn = FakeConn(state)
    _refused("tolerance_missing", conn, result=bare)
    assert dp.SQL_INSERT not in conn.log


def test_epoch_must_be_current(state):
    state.epochs[OWNER] = [1, 2]
    _refused("policy_epoch_changed", FakeConn(state))


def test_no_epoch_refused(state):
    state.epochs.clear()
    _refused("no_policy_epoch", FakeConn(state))


@pytest.mark.parametrize(
    "kw",
    [
        {"mode": "manual"},
        {"mode": dp.CANCEL_MODE},
        {"resource": "positions"},
        {"account": str(uuid.UUID(int=99))},
        # an auto policy names its account; NULL is not a wildcard (#1578 F3)
        {"account": None},
        {"start": datetime(2027, 1, 1)},
        {"end": datetime(2026, 12, 1)},
    ],
)
def test_approval_policy_must_be_a_current_auto_policy(state, kw):
    policy(state, OWNER, POLICY, **kw)
    _refused("approval_policy_invalid", FakeConn(state))


def test_existing_rows_are_not_approved_once_the_policy_ended(state):
    conn = FakeConn(state)
    persist(conn, apply=True)
    policy(conn.committed, OWNER, POLICY, end=datetime(2026, 12, 2, 6))
    with pytest.raises(dp.PersistRefused) as info:
        persist(conn, apply=True)
    assert info.value.code == "approval_policy_invalid"


def test_approval_policy_required_for_accepted_rows(state):
    _refused("approval_policy_missing", FakeConn(state), approval_policy_id=None)


def test_held_rows_need_no_policy(state):
    conn = FakeConn(state)
    rep = persist(conn, cand([C1]), apply=True, approval_policy_id=None)
    assert rep.statuses[key("C")] == "held" and rep.counts["inserted"] == 1


def test_policy_of_another_owner_refused(state):
    state.policies[POLICY] = (str(uuid.UUID(int=77)),) + state.policies[POLICY][1:]
    _refused("approval_policy_invalid", FakeConn(state))


def test_refuses_live_and_unexpected_databases(state):
    _refused("refused_database", FakeConn(state, "openbb_fmp_cache_test"))
    _refused("refused_database", FakeConn(state, "something_else"))
    with pytest.raises(dp.PersistRefused):
        dp.connect_reconciler("openbb_fmp_cache_test", connect=lambda *a, **k: 1 / 0)


def test_existing_id_with_other_content_is_a_conflict(state):
    conn = FakeConn(state)
    persist(conn, apply=True)
    rows(conn.committed)[REF[key("B")]]["outcome"] = "rejected"
    with pytest.raises(dp.PersistRefused) as info:
        persist(conn, apply=True)
    assert info.value.code == "decision_conflict"


def test_racing_duplicate_resolves_to_existing(state):
    class Racing(FakeConn):
        raced = False

        def begin(self):
            super().begin()
            if not Racing.raced:
                Racing.raced = True
                self.fail_insert = Exception(1062, "duplicate")
                ghost = FakeConn(self.committed)
                persist(ghost, apply=True)
                self.committed = ghost.committed

    rep = persist(Racing(state), apply=True)
    assert rep.counts["existing"] == 3 and rep.counts["inserted"] == 0


# ---- snapshots --------------------------------------------------------------------


SNAP_T0 = datetime(2026, 6, 15, 20, 0, tzinfo=timezone.utc)


def snap_cand(rows) -> sp.SnapshotCandidate:
    return sp.SnapshotCandidate(
        owner_id=OWNER,
        account_id=ACCOUNT,
        resource="positions",
        source_kind="snaptrade",
        valid_as_of=SNAP_T0,
        observed_at=SNAP_T0 + timedelta(minutes=1),
        completeness="complete",
        adapter_version="snaptrade-adapter/1",
        normalizer_version="snaptrade-normalize/1",
        source_ref="batch:s",
        policy_epoch=1,
        positions=tuple(rows),
    )


def snap_row(units="10", mv="1000.00", inst=50) -> sp.PositionRow:
    null = Amount(FieldState.NULL)
    return sp.PositionRow(
        instrument_id=str(uuid.UUID(int=inst)),
        position_discriminator="",
        currency="USD",
        units=val(units),
        price=null,
        market_value=val(mv),
        cost_basis_total=null,
        cost_basis_per_unit=null,
    )


def _snap_persist(conn, c, account=ACCT, **kw):
    s = snap("snaptrade", [pos("snaptrade", "p1", day=AFTER)], day=AFTER)
    res = reconcile_positions([s], table(cutover=CUT), auto_approved=AUTO)
    policy(conn.committed, OWNER, POLICY, resource="positions")
    return dp.persist_snapshot_decision(
        conn,
        res,
        s,
        c,
        source_account_id=account,
        approval_policy_id=POLICY,
        now=lambda: NOW,
        **kw,
    )


def test_snapshot_decision_is_persisted_under_the_candidate_ref(state):
    conn = FakeConn(state)
    c = snap_cand([snap_row()])
    rep = _snap_persist(conn, c, apply=True)
    assert list(rep.approvals) == [c.candidate_ref]
    assert rows(conn.committed)[c.candidate_ref]["outcome"] == "accepted"


@pytest.mark.parametrize(
    ("rows_", "account", "code"),
    [
        ([snap_row(units="11")], ACCT, "content_mismatch"),
        ([snap_row(), snap_row(mv="1", inst=51)], ACCT, "content_mismatch"),
        ([snap_row()], "acct-0002", "account_mismatch"),
    ],
)
def test_snapshot_binding_is_checked(state, rows_, account, code):
    conn = FakeConn(state)
    with pytest.raises(dp.PersistRefused) as info:
        _snap_persist(conn, snap_cand(rows_), account, apply=True)
    assert info.value.code == code
    assert conn.committed.decisions == {}


# ---- privacy and grants -----------------------------------------------------------


def test_logs_and_repr_carry_codes_and_counts_only(state, caplog):
    caplog.set_level(logging.DEBUG, logger=dp.__name__)
    rep = persist(FakeConn(state), apply=True)
    text = caplog.text + repr(rep)
    for secret in ("AAA", "25", ACCT, "#r2", "bind1"):
        assert secret not in text


def test_insert_sql_names_every_insert_column_in_order():
    cols = dp.SQL_INSERT.split("(", 1)[1].split(")", 1)[0]
    assert tuple(c.strip() for c in cols.split(",")) == dp.INSERT_COLUMNS
    assert dp.SQL_INSERT.count("%s") == len(dp.INSERT_COLUMNS)


def test_grants_reconciler_insert_only_on_decisions():
    lines = [ln for ln in mp.table_grants_sql().splitlines() if "pdp_reconciler" in ln]
    assert sorted(lines) == sorted(
        [
            "GRANT SELECT ON openbb_portfolio.reconciliation_decisions "
            "TO 'pdp_reconciler';",
            # column-restricted (#1571): never the owner review column
            "GRANT INSERT (" + ", ".join(dp.INSERT_COLUMNS) + ") ON "
            "openbb_portfolio.reconciliation_decisions TO 'pdp_reconciler';",
            "GRANT SELECT ON openbb_portfolio.approval_policies TO 'pdp_reconciler';",
        ]
    )
    assert "'pdp_reconciler'" in mp.roles_sql()
    assert (
        "GRANT SELECT ON openbb_portfolio.policy_epochs TO 'pdp_reconciler';"
        in mc.table_grants_sql()
    )
    assert "'pdp_reconciler'" in mc.roles_sql()
    every = mp.grants_sql() + mc.grants_sql()
    assert not [
        ln
        for ln in every.splitlines()
        if "pdp_reconciler" in ln and ("UPDATE" in ln or "DELETE" in ln)
    ]
    # pdp_reconciler is the only automated decision writer
    writers = [
        ln
        for ln in every.splitlines()
        if "INSERT" in ln and "reconciliation_decisions" in ln
    ]
    # owner_control keeps a column INSERT for #1611 account-mapping rows, never
    # the review column (reviewed owner rows: pdp_owner_reviewer, #1571)
    assert all(
        "'pdp_reconciler'" in ln
        or ("'pdp_owner_control'" in ln and "GRANT INSERT (" in ln)
        for ln in writers
    )
