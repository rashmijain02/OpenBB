"""FS-027 decision persister keyed by publisher revision_ref (#1606). Offline, synthetic."""

# pylint: disable=redefined-outer-name
# ruff: noqa: S101, D103

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db import (
    migrate_compat as mc,
    migrate_publication as mp,
)
from portfolio_utils.portfolio_db.publish import decisions as dp
from portfolio_utils.portfolio_db.reconciliation import (
    OwnerDecision,
    reconcile_activities,
)

from .decision_fakes import FakeConn, State, owner_row, policy
from .reconcile_helpers import ACCT, AFTER, CUT, act, table

OWNER = str(uuid.UUID(int=1))
ACCOUNT = str(uuid.UUID(int=2))
POLICY = str(uuid.UUID(int=3))
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
AUTO = {(ACCT, "activities")}


def ref(tag: str, kind: str = "activity") -> str:
    return f"{kind}:" + dp.sha256_json(tag)


def engine():
    """Run the engine: cancel A#r2, correct B#r2, hold flagged C#r1."""
    ev = [
        act("snaptrade", "A", AFTER),
        act("snaptrade", "A", AFTER, revision=2, status="cancelled"),
        act("snaptrade", "B", AFTER),
        act("snaptrade", "B", AFTER, cash="99.99", revision=2),
        act("snaptrade", "C", AFTER, flags=("source_flagged",)),
    ]
    return reconcile_activities(ev, table(cutover=CUT), auto_approved=AUTO)


BINDINGS = (
    dp.DecisionBinding("snaptrade:A#r2", ref("A2")),
    dp.DecisionBinding("snaptrade:B#r2", ref("B2")),
    dp.DecisionBinding("snaptrade:C#r1", ref("C1")),
)


@pytest.fixture
def state() -> State:
    s = State(epochs={OWNER: [1]})
    policy(s, OWNER, POLICY)
    return s


def persist(conn, result=None, bindings=BINDINGS, **kw):
    kw.setdefault("owner_id", OWNER)
    kw.setdefault("account_id", ACCOUNT)
    kw.setdefault("resource", "activities")
    kw.setdefault("source_kind", "snaptrade")
    kw.setdefault("policy_epoch", 1)
    kw.setdefault("approval_policy_id", POLICY)
    kw.setdefault("now", lambda: NOW)
    return dp.persist_decisions(
        conn, engine() if result is None else result, bindings, **kw
    )


def rows(s: State) -> dict[str, dict]:
    return {d["candidate_ref"]: d for d in s.decisions.values()}


# ---- dry run, apply, idempotency ---------------------------------------------


def test_dry_run_is_the_default_and_writes_nothing(state):
    conn = FakeConn(state)
    rep = persist(conn)
    assert rep.applied is False
    assert rep.counts["inserted"] == 3
    assert state.decisions == {} and conn.commits == 0
    assert dp.SQL_INSERT in conn.log  # planned inside the txn, then rolled back
    assert conn.rollbacks >= 1


def test_apply_writes_engine_decisions_keyed_by_revision_ref(state):
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    s = conn.committed
    got = rows(s)
    assert set(got) == {ref("A2"), ref("B2"), ref("C1")}
    assert (got[ref("A2")]["outcome"], got[ref("A2")]["discrepancy_class"]) == (
        "rejected",
        "cancelled_at_source",
    )
    assert got[ref("B2")]["outcome"] == "accepted"
    assert got[ref("C1")]["outcome"] == "deferred"
    for d in got.values():
        assert d["decided_by"] == "auto_policy"
        assert d["approval_policy_id"] == POLICY
        assert d["policy_epoch"] == 1
        assert d["compared_source_kind"] == "snaptrade"
        assert d["owner_id"] == OWNER
    # the cancellation and the correction can publish; the held row cannot
    assert rep.approvals == {
        ref("A2"): got[ref("A2")]["id"],
        ref("B2"): got[ref("B2")]["id"],
    }
    assert rep.statuses[ref("C1")] == "held"
    assert rep.counts["inserted"] == 3 and conn.commits == 1


def test_rerun_writes_nothing_and_returns_the_same_approvals(state):
    conn = FakeConn(state)
    first = persist(conn, apply=True)
    later = persist(conn, apply=True, now=lambda: NOW.replace(hour=23))
    assert later.counts["inserted"] == 0 and later.counts["existing"] == 3
    assert later.approvals == first.approvals
    assert len(conn.committed.decisions) == 3


def test_row_ids_are_deterministic_across_databases(state):
    a, b = FakeConn(state), FakeConn(State(epochs={OWNER: [1]}))
    policy(b.committed, OWNER, POLICY)
    ra = persist(a, apply=True)
    rb = persist(b, apply=True, now=lambda: NOW.replace(year=2027))
    assert ra.approvals == rb.approvals
    assert sorted(a.committed.decisions) == sorted(b.committed.decisions)


def test_id_depends_on_epoch_and_revision_ref():
    d = engine().decisions[0]
    base = dp.decision_row_id(OWNER, ref("x"), d, 1, POLICY, "snaptrade")
    assert base == dp.decision_row_id(OWNER, ref("x"), d, 1, POLICY, "snaptrade")
    assert base != dp.decision_row_id(OWNER, ref("y"), d, 1, POLICY, "snaptrade")
    assert base != dp.decision_row_id(OWNER, ref("x"), d, 2, POLICY, "snaptrade")
    uuid.UUID(base)


# ---- owner decisions and holds win -------------------------------------------


def test_owner_rejection_is_kept_and_never_becomes_accepted(state):
    rejected = str(uuid.UUID(int=10))
    owner_row(state, OWNER, rejected, ref("B2"), "rejected")
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    assert rep.statuses[ref("B2")] == "owner_rejected"
    assert ref("B2") not in rep.approvals
    b2 = [
        d for d in conn.committed.decisions.values() if d["candidate_ref"] == ref("B2")
    ]
    assert [d["id"] for d in b2] == [rejected]  # nothing added, nothing changed


def test_owner_acceptance_is_never_overwritten_by_an_engine_run(state):
    mine = str(uuid.UUID(int=11))
    owner_row(state, OWNER, mine, ref("C1"), "accepted", klass="none")
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    assert rep.approvals[ref("C1")] == mine
    assert rep.statuses[ref("C1")] == "owner_accepted"
    c1 = [
        d for d in conn.committed.decisions.values() if d["candidate_ref"] == ref("C1")
    ]
    assert len(c1) == 1 and c1[0]["outcome"] == "accepted"


def test_owner_acceptance_from_an_old_epoch_does_not_approve(state):
    owner_row(state, OWNER, str(uuid.UUID(int=12)), ref("B2"), "accepted", epoch=0)
    rep = persist(FakeConn(state), apply=True)
    assert rep.statuses[ref("B2")] == "owner_pending"
    assert ref("B2") not in rep.approvals


def test_held_ref_is_never_auto_accepted_later(state):
    held = str(uuid.UUID(int=13))
    owner_row(state, OWNER, held, ref("B2"), "deferred", decided_by="auto_policy")
    conn = FakeConn(state)
    rep = persist(conn, apply=True)
    assert rep.statuses[ref("B2")] == "held"
    assert ref("B2") not in rep.approvals
    b2 = [
        d for d in conn.committed.decisions.values() if d["candidate_ref"] == ref("B2")
    ]
    assert [d["outcome"] for d in b2] == ["deferred"]


def test_engine_owner_decision_is_never_forged_as_an_owner_row(state):
    ev = act("snaptrade", "D", AFTER)
    od = OwnerDecision("od-1", ev.evidence_id, ev.content_hash, "accept")
    res = reconcile_activities([ev], table(), owner_decisions=[od])
    (d,) = res.decisions
    assert d.decided_by == "owner"
    conn = FakeConn(state)
    rep = persist(
        conn, res, (dp.DecisionBinding(ev.evidence_id, ref("D")),), apply=True
    )
    assert rep.statuses[ref("D")] == "owner_pending"
    assert rep.approvals == {} and conn.committed.decisions == {}


def test_attached_only_acceptance_is_not_published_or_written(state):
    c = act("csv_import", "E", AFTER)
    a = act("snaptrade", "E", AFTER)
    res = reconcile_activities([c, a], table(), auto_approved=AUTO)
    d = next(x for x in res.decisions if x.candidate_ref == a.evidence_id)
    assert d.outcome == "accepted"
    assert d.decision_id not in {f.decision_id for f in res.facts}
    conn = FakeConn(state)
    rep = persist(conn, res, (dp.DecisionBinding(a.evidence_id, ref("E")),), apply=True)
    assert rep.statuses[ref("E")] == "not_publishable"
    assert rep.approvals == {} and conn.committed.decisions == {}


# ---- refusals -----------------------------------------------------------------


def _refused(code, conn, **kw):
    with pytest.raises(dp.PersistRefused) as info:
        persist(conn, apply=True, **kw)
    assert info.value.code == code
    assert conn.committed.decisions == {} or code == "decision_conflict"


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
        {"resource": "positions"},
        {"account": str(uuid.UUID(int=99))},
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


def test_approval_policy_required_for_auto_rows(state):
    _refused("approval_policy_missing", FakeConn(state), approval_policy_id=None)


def test_policy_of_another_owner_refused(state):
    state.policies[POLICY] = (str(uuid.UUID(int=77)),) + state.policies[POLICY][1:]
    _refused("approval_policy_invalid", FakeConn(state))


@pytest.mark.parametrize(
    "bindings,code",
    [
        ((dp.DecisionBinding("snaptrade:Z#r1", ref("Z")),), "decision_missing"),
        ((dp.DecisionBinding("snaptrade:B#r2", ref("B", "snapshot")),), "invalid_ref"),
        ((dp.DecisionBinding("snaptrade:B#r2", "activity:xyz"),), "invalid_ref"),
        (
            (
                dp.DecisionBinding("snaptrade:B#r2", ref("B")),
                dp.DecisionBinding("snaptrade:C#r1", ref("B")),
            ),
            "duplicate_binding",
        ),
        ((), "empty_bindings"),
    ],
)
def test_binding_validation(state, bindings, code):
    _refused(code, FakeConn(state), bindings=bindings)


def test_superseded_revision_has_no_decision(state):
    _refused(
        "decision_missing",
        FakeConn(state),
        bindings=(dp.DecisionBinding("snaptrade:B#r1", ref("B1")),),
    )


def test_refuses_live_and_unexpected_databases(state):
    _refused("refused_database", FakeConn(state, "openbb_fmp_cache_test"))
    _refused("refused_database", FakeConn(state, "something_else"))
    with pytest.raises(dp.PersistRefused):
        dp.connect_reconciler("openbb_fmp_cache_test", connect=lambda *a, **k: 1 / 0)


def test_existing_id_with_other_content_is_a_conflict(state):
    conn = FakeConn(state)
    persist(conn, apply=True)
    row = rows(conn.committed)[ref("B2")]
    row["outcome"] = "rejected"
    with pytest.raises(dp.PersistRefused) as info:
        persist(conn, apply=True)
    assert info.value.code == "decision_conflict"


def test_racing_duplicate_resolves_to_existing(state):
    conn = FakeConn(state)
    persist(conn, apply=True)
    conn.committed.decisions.clear()
    conn.fail_insert = None
    # simulate a racing writer: first INSERT raises 1062, the retry sees the rows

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

    r = Racing(conn.committed)
    rep = persist(r, apply=True)
    assert rep.counts["existing"] == 3 and rep.counts["inserted"] == 0


# ---- privacy and grants -----------------------------------------------------------


def test_logs_and_repr_carry_codes_and_counts_only(state, caplog):
    caplog.set_level(logging.DEBUG, logger=dp.__name__)
    rep = persist(FakeConn(state), apply=True)
    text = caplog.text + repr(rep)
    for secret in ("AAA", "12.34", "99.99", ACCT, "snaptrade:A#r2"):
        assert secret not in text


def test_insert_sql_names_every_insert_column_in_order():
    cols = dp.SQL_INSERT.split("(", 1)[1].split(")", 1)[0]
    assert tuple(c.strip() for c in cols.split(",")) == dp.INSERT_COLUMNS
    assert dp.SQL_INSERT.count("%s") == len(dp.INSERT_COLUMNS)


def test_grants_reconciler_insert_only_on_decisions():
    lines = [ln for ln in mp.table_grants_sql().splitlines() if "pdp_reconciler" in ln]
    assert sorted(lines) == sorted(
        [
            "GRANT SELECT, INSERT ON openbb_portfolio.reconciliation_decisions "
            "TO 'pdp_reconciler';",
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
