"""Unit tests: auto-publish policy gate (FS-037, #1578).

Synthetic data only; a fake connection dispatches on the module's SQL constants.
"""

# ruff: noqa: S101,D101,D102,D103
# pylint: disable=redefined-outer-name,protected-access

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone

import pytest
from portfolio_utils.portfolio_db.policy import auto_publish as ap
from portfolio_utils.portfolio_db.publish import (
    activities as act,
    decisions as dp,
    snapshots as sp,
)
from portfolio_utils.portfolio_db.reconciliation.types import (
    Decision,
    ReconciliationResult,
)

OWNER = str(uuid.UUID(int=1))
ACCOUNT = str(uuid.UUID(int=2))
OTHER = str(uuid.UUID(int=3))
CONSENT = str(uuid.UUID(int=4))
SRC = "acct-src-1"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ADAPTER = "fs-024/1"
NORM = "snaptrade-activities/1"
ON = {ap.ENABLE_ENV: "1"}
TOL = str(uuid.UUID(int=10))
CAN = str(uuid.UUID(int=11))


def binding(**kw) -> ap.PolicyBinding:
    base = {
        "source_kind": "snaptrade",
        "adapter_version": ADAPTER,
        "normalizer_version": NORM,
        "consent_policy_id": CONSENT,
    }
    base.update(kw)
    return ap.PolicyBinding(**base)


def facts(**kw) -> ap.BatchFacts:
    base = {
        "account_id": ACCOUNT,
        "resource": "activities",
        "source_kind": "snaptrade",
        "adapter_version": ADAPTER,
        "normalizer_version": NORM,
        "rows": 3,
        "corrections": 0,
        "breaches": 0,
    }
    base.update(kw)
    return ap.BatchFacts(**base)


CONSENTS = (ap.Consent(CONSENT, frozenset({"accounts", "transactions", "positions"})),)
POLICIES = (ap.ScopePolicy(TOL, ap.TOLERANCE_MODE, binding()),)


def ev(f=None, policies=POLICIES, consents=CONSENTS, bound=True):
    return ap.evaluate(f or facts(), policies, consents, account_bound=bound)


# ---- off by default -----------------------------------------------------------


def test_off_by_default_and_only_exact_one_enables():
    assert ap.enabled({}) is False
    for v in ("0", "true", "yes", " 1", "1 "):
        assert ap.enabled({ap.ENABLE_ENV: v}) is False
    assert ap.enabled(ON) is True


# ---- evaluate -----------------------------------------------------------------


def test_clean_batch_under_its_binding_has_no_exception():
    assert ev() == ()


def test_unbound_account_is_new_and_unbound_resource_is_not_bound():
    assert ev(policies=(), bound=False) == (ap.EXC_NEW_ACCOUNT,)
    assert ev(policies=(), bound=True) == (ap.EXC_NOT_BOUND,)
    cancel_only = (ap.ScopePolicy(CAN, ap.CANCEL_MODE, binding()),)
    assert ev(policies=cancel_only) == (ap.EXC_NOT_BOUND,)


@pytest.mark.parametrize(
    "field,value",
    [
        ("adapter_version", "fs-024/2"),
        ("normalizer_version", "snaptrade-activities/2"),
        ("source_kind", "csv_import"),
    ],
)
def test_schema_change(field, value):
    assert ap.EXC_SCHEMA in ev(facts(**{field: value}))


def test_permission_change_on_replaced_revoked_or_ambiguous_consent():
    other = ap.Consent(str(uuid.UUID(int=9)), CONSENTS[0].resources)
    assert ev(consents=(other,)) == (ap.EXC_PERMISSION,)
    assert ev(consents=()) == (ap.EXC_PERMISSION,)
    assert ev(consents=(CONSENTS[0], other)) == (ap.EXC_PERMISSION,)


def test_capability_change_when_consent_drops_the_resource():
    narrowed = (ap.Consent(CONSENT, frozenset({"accounts", "positions"})),)
    assert ev(consents=narrowed) == (ap.EXC_CAPABILITY,)


def test_material_correction_uses_greater_or_equal():
    pol = (ap.ScopePolicy(TOL, ap.TOLERANCE_MODE, binding(pause_at_corrections=2)),)
    assert ev(facts(corrections=1), policies=pol) == ()
    assert ev(facts(corrections=2), policies=pol) == (ap.EXC_CORRECTION,)
    # default limit 1: any correction is material
    assert ev(facts(corrections=1)) == (ap.EXC_CORRECTION,)


def test_threshold_breach_on_engine_breach_or_row_limit_greater_or_equal():
    assert ev(facts(breaches=1)) == (ap.EXC_THRESHOLD,)
    pol = (ap.ScopePolicy(TOL, ap.TOLERANCE_MODE, binding(pause_at_rows=5)),)
    assert ev(facts(rows=4), policies=pol) == ()
    assert ev(facts(rows=5), policies=pol) == (ap.EXC_THRESHOLD,)


def test_unversioned_and_ambiguous_policies():
    assert ev(policies=(ap.ScopePolicy(TOL, ap.TOLERANCE_MODE, None),)) == (
        ap.EXC_UNVERSIONED,
    )
    two = (*POLICIES, ap.ScopePolicy(CAN, ap.TOLERANCE_MODE, binding()))
    assert ev(policies=two) == (ap.EXC_AMBIGUOUS,)


def test_cancellation_policy_binding_is_checked_too():
    pol = (*POLICIES, ap.ScopePolicy(CAN, ap.CANCEL_MODE, binding(adapter_version="x")))
    assert ev(policies=pol) == (ap.EXC_SCHEMA,)


def test_binding_json_round_trip_and_rejects_foreign_json():
    b = binding(pause_at_rows=7)
    assert ap.PolicyBinding.from_json(b.to_json()) == b
    assert ap.PolicyBinding.from_json(None) is None
    assert ap.PolicyBinding.from_json('{"value_floor": "1"}') is None
    bad = json.loads(b.to_json())
    bad["pause_at_rows"] = 0
    assert ap.PolicyBinding.from_json(json.dumps(bad)) is None
    with pytest.raises(ValueError):
        binding(consent_policy_id="")


# ---- facts --------------------------------------------------------------------


def row(name: str, **kw) -> act.ActivityRevisionRow:
    base = {
        "lineage_key": f"snaptrade:b1:{SRC}:{name}",
        "activity_class": "buy",
        "trade_date": date(2026, 12, 1),
        "original_type": "BUY",
        "currency": "USD",
        "valid_as_of": datetime(2026, 12, 16, 21, 0),
    }
    base.update(kw)
    return act.ActivityRevisionRow(**base)


def candidate(rows, epoch=5) -> act.ActivityCandidate:
    return act.ActivityCandidate(
        owner_id=OWNER,
        account_id=ACCOUNT,
        source_kind="snaptrade",
        valid_as_of=datetime(2026, 12, 16, 21, 0),
        observed_at=datetime(2026, 12, 16, 22, 0),
        adapter_version=ADAPTER,
        normalizer_version=NORM,
        source_ref="batch:1",
        policy_epoch=epoch,
        rows=tuple(rows),
    )


def decision(klass: str, account=SRC, resource="activities") -> Decision:
    return Decision(
        decision_id=str(uuid.uuid4()),
        candidate_ref="x",
        resource=resource,
        account_id=account,
        outcome="needs_review",
        discrepancy_class=klass,
        reasons=(),
        evidence_refs=(),
        decided_by="auto_policy",
        precedence_rule_id=None,
    )


def test_activity_facts_count_corrections_not_cancellations_and_breaches():
    rows = [
        row("a"),
        row("b", supersedes_content_sha256="0" * 64),
        row("c", supersedes_content_sha256="1" * 64, lifecycle="cancelled"),
    ]
    res = ReconciliationResult(
        facts=(),
        decisions=(
            decision("arithmetic_mismatch"),
            decision("semantic_mismatch"),
            decision("freshness"),
            decision("arithmetic_mismatch", account="acct-other"),
            decision("arithmetic_mismatch", resource="positions"),
        ),
    )
    f = ap.activity_facts(candidate(rows), res, SRC)
    assert (f.rows, f.corrections, f.breaches) == (3, 1, 2)


# ---- gate with a fake connection ---------------------------------------------


class DB:
    def __init__(self) -> None:
        self.epochs = [5]
        self.policies: dict[str, dict] = {}
        self.consents = [(CONSENT, json.dumps(["accounts", "transactions"]))]
        self.log: list[str] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, pid, mode=ap.TOLERANCE_MODE, account=ACCOUNT, **kw):
        tol = kw.pop("tolerance", binding().to_json())
        self.policies[pid] = {
            "owner": OWNER,
            "account": account,
            "resource": kw.pop("resource", "activities"),
            "mode": mode,
            "tolerance": tol,
            "start": kw.pop("start", datetime(2026, 12, 1)),
            "end": None,
            "reason": None,
        }


class Cur:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.db = conn.db
        self.out: list = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        db, self.out = self.db, []
        db.log.append(sql)
        if sql == sp.SQL_DATABASE:
            self.out = [("openbb_portfolio",)]
        elif sql == sp.SQL_SQL_MODE:
            self.out = [("STRICT_TRANS_TABLES",)]
        elif sql == dp.SQL_EPOCHS:
            self.out = [(e,) for e in db.epochs]
        elif sql == ap.SQL_SCOPE_POLICIES:
            owner, account, resource = params
            self.out = [
                (pid, p["mode"], p["tolerance"], p["start"])
                for pid, p in sorted(self._view().items())
                if (p["owner"], p["account"], p["resource"])
                == (owner, account, resource)
                and p["end"] is None
            ]
        elif sql == ap.SQL_ACCOUNT_BOUND:
            owner, account = params
            self.out = [
                (
                    sum(
                        1
                        for p in self._view().values()
                        if (p["owner"], p["account"]) == (owner, account)
                        and p["end"] is None
                    ),
                )
            ]
        elif sql == ap.SQL_ACTIVE_CONSENTS:
            self.out = list(db.consents)
        elif sql == ap.SQL_END_POLICY:
            at, reason, owner, pid = params
            self.conn.pending.append((pid, at, reason))
            self.rowcount = 1

    def _view(self):
        view = {k: dict(v) for k, v in self.db.policies.items()}
        for pid, at, reason in self.conn.pending:
            view[pid].update(end=at, reason=reason)
        return view

    def fetchall(self):
        return list(self.out)

    def fetchone(self):
        return self.out[0] if self.out else None


class Conn:
    def __init__(self, db: DB) -> None:
        self.db = db
        self.pending: list = []

    def cursor(self):
        return Cur(self)

    def begin(self):
        self.pending = []

    def commit(self):
        for pid, at, reason in self.pending:
            self.db.policies[pid].update(end=at, reason=reason)
        self.pending = []
        self.db.commits += 1

    def rollback(self):
        self.pending = []
        self.db.rollbacks += 1


@pytest.fixture
def persisted(monkeypatch):
    calls: list[dict] = []

    def fake(conn, result, evidence, cand, **kw):
        calls.append(kw)
        return dp.PersistReport(kw["apply"], {}, {}, {})

    monkeypatch.setattr(dp, "persist_activity_decisions", fake)
    return calls


def gate(db, rows=(), result=None, env=ON, apply=True, epoch=5):
    return ap.auto_publish_activities(
        Conn(db),
        result or ReconciliationResult(facts=(), decisions=()),
        (),
        candidate(rows or [row("a")], epoch=epoch),
        source_account_id=SRC,
        apply=apply,
        now=lambda: NOW,
        env=env,
    )


def test_disabled_routes_to_review_without_any_sql(persisted):
    db = DB()
    db.add(TOL)
    out = gate(db, env={})
    assert (out.route, out.exceptions) == (ap.ROUTE_REVIEW, (ap.EXC_DISABLED,))
    assert db.log == [] and persisted == []


def test_clean_batch_goes_to_the_persister_with_the_bound_policies(persisted):
    db = DB()
    db.add(TOL)
    db.add(CAN, mode=ap.CANCEL_MODE)
    out = gate(db)
    assert out.route == ap.ROUTE_AUTO and out.exceptions == ()
    assert persisted[0]["approval_policy_id"] == TOL
    assert persisted[0]["cancellation_policy_id"] == CAN
    assert all(p["end"] is None for p in db.policies.values())


def test_new_account_goes_to_review_and_pauses_nothing(persisted):
    db = DB()
    db.add(TOL, account=OTHER)
    out = gate(db)
    assert (out.route, out.exceptions, out.paused) == (
        ap.ROUTE_REVIEW,
        (ap.EXC_NEW_ACCOUNT,),
        (),
    )
    assert persisted == [] and db.policies[TOL]["end"] is None


def test_material_correction_pauses_the_scope_and_goes_to_review(persisted):
    db = DB()
    db.add(TOL)
    db.add(CAN, mode=ap.CANCEL_MODE)
    db.add("other-scope", resource="positions")
    out = gate(db, rows=[row("a", supersedes_content_sha256="0" * 64)])
    assert out.route == ap.ROUTE_REVIEW and out.exceptions == (ap.EXC_CORRECTION,)
    assert set(out.paused) == {TOL, CAN}
    assert persisted == []
    for pid in (TOL, CAN):
        assert db.policies[pid]["reason"] == "paused:material_correction"
        assert db.policies[pid]["end"] == NOW.replace(tzinfo=None)
    assert db.policies["other-scope"]["end"] is None  # only that scope
    assert db.commits == 1


def test_threshold_breach_pauses(persisted):
    db = DB()
    db.add(TOL)
    res = ReconciliationResult(facts=(), decisions=(decision("arithmetic_mismatch"),))
    out = gate(db, result=res)
    assert out.exceptions == (ap.EXC_THRESHOLD,) and out.paused == (TOL,)
    assert persisted == []


def test_permission_change_pauses(persisted):
    db = DB()
    db.add(TOL)
    db.consents = [(str(uuid.UUID(int=99)), json.dumps(["transactions"]))]
    out = gate(db)
    assert out.exceptions == (ap.EXC_PERMISSION,) and out.paused == (TOL,)


def test_schema_change_pauses(persisted):
    db = DB()
    db.add(TOL, tolerance=binding(normalizer_version="old/0").to_json())
    out = gate(db)
    assert out.exceptions == (ap.EXC_SCHEMA,) and out.paused == (TOL,)


def test_dry_run_pauses_nothing(persisted):
    db = DB()
    db.add(TOL)
    out = gate(db, rows=[row("a", supersedes_content_sha256="0" * 64)], apply=False)
    assert out.paused == (TOL,) and out.applied is False
    assert db.policies[TOL]["end"] is None and db.commits == 0


def test_stale_candidate_epoch_is_refused(persisted):
    db = DB()
    db.add(TOL)
    with pytest.raises(ap.AutoPublishRefused) as err:
        gate(db, epoch=4)
    assert err.value.code == "policy_epoch_changed"
    assert persisted == [] and db.commits == 0


def test_future_policy_is_not_current(persisted):
    db = DB()
    db.add(TOL, start=datetime(2027, 1, 1))
    out = gate(db)
    assert out.exceptions == (ap.EXC_NOT_BOUND,)


def test_snapshot_route_only_for_positions():
    snap = sp.SnapshotCandidate(
        owner_id=OWNER,
        account_id=ACCOUNT,
        resource="balances",
        source_kind="snaptrade",
        valid_as_of=NOW,
        observed_at=NOW,
        completeness="complete_empty",
        adapter_version=ADAPTER,
        normalizer_version="snaptrade-normalize/1",
        source_ref="batch:2",
        policy_epoch=5,
    )
    with pytest.raises(ap.AutoPublishRefused):
        ap.auto_publish_snapshot(
            Conn(DB()),
            ReconciliationResult(facts=(), decisions=()),
            None,
            snap,
            source_account_id=SRC,
            env=ON,
        )
