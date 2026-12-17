"""CSV and SnapTrade adapters + repository (FS-027, #1568). Synthetic data only."""

# ruff: noqa: D103, D401, S311

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from portfolio_utils.import_wizard.importers import (
    CORRECTION,
    POSITIONS_TABLE,
    StagedRecord,
)
from portfolio_utils.portfolio_db.reconciliation import (
    EvidenceConflictError,
    InMemoryReconciliationRepository,
    ReconciliationRepository,
    csv_activity_evidence,
    csv_position_snapshots,
    reconcile_activities,
    run_reconciliation,
    snaptrade_activity_evidence,
    snaptrade_position_snapshot,
)
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.activity_types import NormalizedActivity
from portfolio_utils.snaptrade_normalize.positions import (
    NormalizedInstrument,
    NormalizedPosition,
    PositionsSnapshot,
)

from .reconcile_helpers import ACCT, act, table

ACCOUNT_MAP = {"Brokerage (****1234)": ACCT}


def _csv_act(action="dividend", amount="12.34", qty="0.000", fp="f" * 64, flags=()):
    values = {
        "institution": "fidelity",
        "account_name": "Brokerage (****1234)",
        "trade_date": "2026-03-02",
        "settle_date": None,
        "action": action,
        "action_text": "SYNTHETIC",
        "symbol": "AAA",
        "quantity": qty,
        "amount": amount,
        "currency": "USD",
        "fingerprint": fp,
    }
    return StagedRecord(3, [], "account_activity", values, list(flags))


def _api_act(kind="dividend", cash="12.34", units="0", review_flags=(), rev=1):
    return NormalizedActivity(
        source="snaptrade",
        account_masked="****1234",
        identity_key="k" * 64,
        identity_kind="provider_id",
        provider_activity_id="p-1",
        occurrence_index=1,
        original_type="DIVIDEND",
        kind=kind,
        lifecycle="event",
        cash_effect=Decimal(cash),
        cash_currency="USD",
        quantity_effect=Decimal(units),
        price=None,
        fee=None,
        fx_rate=None,
        event_date=date(2026, 3, 2),
        date_precision="date",
        event_time=None,
        settlement_date=None,
        instrument_kind="cs",
        instrument={"symbol": "AAA", "id": "inst-1"},
        states={"amount": "present", "units": "zero"},
        income_effect=True,
        performance_flow=True,
        status="effective",
        revision=rev,
        outcome="new",
        content_hash="h" * 64,
        review_flags=tuple(review_flags),
    )


def test_csv_activity_maps_to_comparable_decimal_evidence():
    (ev,), skipped = csv_activity_evidence([_csv_act()], ACCOUNT_MAP)
    assert skipped == {}
    assert ev.source_kind == "csv_import" and ev.approved
    assert ev.fact_key == "csv_import:" + "f" * 64
    assert ev.kind == "dividend" and ev.account_id == ACCT
    assert ev.cash.value == Decimal("12.34") and isinstance(ev.cash.value, Decimal)
    assert ev.quantity.value == Decimal("0")
    assert ev.effective_date == date(2026, 3, 2)


@pytest.mark.parametrize(
    "action,amount,kind",
    [
        ("transfer", "100.00", "transfer_in"),
        ("transfer", "-100.00", "transfer_out"),
        ("contribution", "100.00", "transfer_in"),
        ("distribution", "-100.00", "transfer_out"),
        ("other", "1.00", "unknown"),
        ("cap_gain_dist", "1.00", "dividend"),
    ],
)
def test_csv_action_kind_mapping(action, amount, kind):
    (ev,), _ = csv_activity_evidence([_csv_act(action, amount)], ACCOUNT_MAP)
    assert ev.kind == kind


def test_csv_correction_flags_and_unmapped_accounts():
    rec = _csv_act(flags=[(CORRECTION, "amount is not a number")])
    (ev,), _ = csv_activity_evidence([rec], ACCOUNT_MAP)
    assert "csv_correction" in ev.flags
    evs, skipped = csv_activity_evidence([_csv_act()], {})
    assert evs == () and skipped == {"unmapped_account": 1}


def test_csv_positions_grouped_into_snapshots_from_float_values():
    def row(sym, qty, value):
        return StagedRecord(
            2,
            [],
            POSITIONS_TABLE,
            {
                "snapshot_date": "2026-03-02 00:00:00",
                "account_name": "Brokerage (****1234)",
                "symbol": sym,
                "quantity": qty,
                "current_value": value,
                "acquired": None,
            },
        )

    snaps, skipped = csv_position_snapshots(
        [row("AAA", 10.0, 1000.1), row("BBB", 2.5, 250.0)], ACCOUNT_MAP
    )
    assert skipped == {}
    (s,) = snaps
    assert s.account_id == ACCT and s.as_of == date(2026, 3, 2) and s.complete
    qty = {p.instrument.symbol: p.quantity.value for p in s.positions}
    assert qty == {"AAA": Decimal("10.0"), "BBB": Decimal("2.5")}
    assert {p.cash.value for p in s.positions} == {Decimal("1000.1"), Decimal("250.0")}


def test_snaptrade_activity_adapter_and_end_to_end_match():
    (api,), _ = snaptrade_activity_evidence([_api_act()], ACCT)
    assert api.fact_key == f"snaptrade:{ACCT}:" + "k" * 64
    assert api.quantity.state is t.FieldState.VALUE and api.flags == ()
    (csv,), _ = csv_activity_evidence([_csv_act()], ACCOUNT_MAP)
    res = reconcile_activities([csv, api], table())
    assert res.facts[0].attached_evidence_ids == (api.evidence_id,)


def test_snaptrade_non_publishable_record_flagged():
    (api,), _ = snaptrade_activity_evidence(
        [_api_act(review_flags=("sign_conflict_cash",))], ACCT
    )
    assert "source_not_publishable" in api.flags


def _instrument(**kw):
    base = dict(
        identity_key="snaptrade:stock:inst-1",
        provider_instrument_id="inst-1",
        kind="stock",
        identifiers=(("cusip", "111111111"),),
        symbol="AAA",
        description=None,
        exchange=None,
        currency="USD",
        supported=True,
    )
    base.update(kw)
    return NormalizedInstrument(**base)


def test_snaptrade_position_snapshot_adapter():
    position = NormalizedPosition(
        account_id="remote-1",
        instrument=_instrument(),
        quantity=t.Amount(t.FieldState.VALUE, Decimal("10")),
        price=t.Amount(t.FieldState.VALUE, Decimal("100.5")),
        cost_basis=t.Amount(t.FieldState.NULL),
        currency="USD",
        cash_equivalent=False,
        notes=(),
    )
    snapshot = PositionsSnapshot(
        account_id="remote-1",
        as_of=datetime(2026, 3, 2, 21, 0, tzinfo=timezone.utc),
        positions=(position,),
        is_verified_empty=False,
        notes=(),
        normalizer_version="v",
        content_hash="c" * 64,
    )
    s = snaptrade_position_snapshot(snapshot, ACCT)
    (p,) = s.positions
    assert p.instrument.identifiers == (("cusip", "111111111"),)
    assert p.cash.value == Decimal("1005.0")
    assert s.complete and s.as_of == date(2026, 3, 2)
    partial = dataclasses.replace(
        snapshot, notes=(t.CoverageNote(t.NOTE_INITIAL_SYNC_INCOMPLETE),)
    )
    assert not snaptrade_position_snapshot(partial, ACCT).complete


# --- repository -----------------------------------------------------------------


def test_repository_evidence_is_append_only():
    repo = InMemoryReconciliationRepository()
    assert isinstance(repo, ReconciliationRepository)
    a = act("snaptrade", "id1")
    assert repo.add_evidence(a) is True
    assert repo.add_evidence(a) is False  # replay of identical evidence
    with pytest.raises(EvidenceConflictError):
        repo.add_evidence(act("snaptrade", "id1", cash="1.00"))
    assert repo.evidence() == (a,)


def test_run_reconciliation_idempotent_one_effective_fact_per_key():
    repo = InMemoryReconciliationRepository()
    for ev in (act("csv_import", "fp1"), act("snaptrade", "id1")):
        repo.add_evidence(ev)
    first = run_reconciliation(repo, table())
    for _ in range(10):
        again = run_reconciliation(repo, table())
    assert again == first
    facts = repo.effective_facts()
    assert len(facts) == 1
    assert len(repo.decisions()) == len(first.decisions)
    # Evidence untouched by reconciliation.
    assert len(repo.evidence()) == 2


def test_repository_keeps_fact_history_when_effective_fact_changes():
    repo = InMemoryReconciliationRepository()
    c = act("csv_import", "fp1")
    a = act("snaptrade", "id1")
    repo.add_evidence(c)
    repo.add_evidence(a)
    run_reconciliation(repo, table())
    repo.add_evidence(act("snaptrade", "id1", cash="13.00", revision=2))
    run_reconciliation(repo, table())
    (fact,) = repo.effective_facts()
    assert fact.attached_evidence_ids == ()
    assert len(repo.fact_history(fact.fact_key)) == 2
