"""AT-13 (#1652): reconciliation never settles a wash-sale adjustment or an unvested award.

Synthetic fixtures only; runs through the real normalizers and adapters.
"""

# ruff: noqa: D103, D401

from __future__ import annotations

from datetime import datetime, timezone

from portfolio_utils.portfolio_db.reconciliation import (
    reconcile_activities,
    reconcile_positions,
    snaptrade_activity_evidence,
    snaptrade_position_snapshot,
)
from portfolio_utils.snaptrade_normalize.activities import normalize_activity_pages
from portfolio_utils.snaptrade_normalize.positions import normalize_positions

from ..snaptrade.isolation import CANARY_ACCOUNT_NUMBER, load_fixture
from .reconcile_helpers import ACCT, act, pos, snap, table


def _activity_evidence():
    batch = normalize_activity_pages(
        [load_fixture("transactions/transactions_unknown_wash_sale.json")],
        account_ref=CANARY_ACCOUNT_NUMBER,
    )
    evidence, skipped = snaptrade_activity_evidence(batch.activities, ACCT)
    assert skipped == {}
    return batch, {e.kind: e for e in evidence}


def test_wash_sale_adjustment_evidence_flagged_not_publishable():
    _, by_kind = _activity_evidence()
    assert by_kind["unknown"].flags == ("source_not_publishable",)
    assert by_kind["sell"].flags == ()


def test_wash_sale_adjustment_held_never_a_fact():
    _, by_kind = _activity_evidence()
    adj = by_kind["unknown"]
    res = reconcile_activities([adj], table())
    (d,) = [d for d in res.decisions if d.candidate_ref == adj.evidence_id]
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "source_flagged")
    # Secondary: nothing was settled from the held record.
    assert res.facts == ()


def test_wash_sale_adjustment_held_when_an_unrelated_csv_record_shares_instrument_and_date():
    _, by_kind = _activity_evidence()
    adj = by_kind["unknown"]
    same_day_csv_record = act(
        "csv_import",
        "fp-wash",
        day=adj.effective_date,
        kind="unknown",
        qty="0",
        cash="100.00",
        symbol=adj.instrument.symbol,
    )
    res = reconcile_activities([same_day_csv_record, adj], table())
    (d,) = [d for d in res.decisions if d.candidate_ref == adj.evidence_id]
    assert d.outcome == "needs_review" and "source_flagged" in d.reasons
    assert all(adj.evidence_id not in f.attached_evidence_ids for f in res.facts)


def _plan_snapshot():
    raw = normalize_positions(
        "00000000-0000-4000-8000-000000000101",
        load_fixture("positions/positions_unvested_stock_plan.json"),
    )
    assert raw.as_of == datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc)
    return snaptrade_position_snapshot(raw, ACCT)


def test_unvested_award_position_flagged_unsupported():
    s = _plan_snapshot()
    flagged = [p for p in s.positions if p.flags]
    assert len(flagged) == 2
    for p in flagged:
        assert "unsupported_instrument" in p.flags
    assert [p for p in s.positions if not p.flags][0].quantity.value == 10


def test_snapshot_with_unvested_award_is_held_never_settled():
    s = _plan_snapshot()
    res = reconcile_positions([s], table())
    (d,) = [d for d in res.decisions if d.candidate_ref == s.snapshot_id]
    assert d.outcome == "needs_review" and "source_flagged" in d.reasons
    assert res.facts == ()


def test_unvested_award_held_when_a_csv_snapshot_holds_the_same_symbol():
    s = _plan_snapshot()
    csv_snapshot = snap(
        "csv_import",
        [pos("csv_import", "a", "CNRYX", "10", "1000.00", day=s.as_of)],
        day=s.as_of,
    )
    res = reconcile_positions([csv_snapshot, s], table())
    (d,) = [d for d in res.decisions if d.candidate_ref == s.snapshot_id]
    assert d.outcome == "needs_review" and "source_flagged" in d.reasons
    assert all(s.snapshot_id not in f.attached_evidence_ids for f in res.facts)


def test_award_reported_as_stock_snapshot_held_never_settled_1661():
    raw = normalize_positions(
        "00000000-0000-4000-8000-000000000101",
        load_fixture("positions/positions_unvested_award_reported_as_stock.json"),
    )
    s = snaptrade_position_snapshot(raw, ACCT)
    assert len([p for p in s.positions if p.flags]) == 2
    res = reconcile_positions([s], table())
    (d,) = [d for d in res.decisions if d.candidate_ref == s.snapshot_id]
    assert d.outcome == "needs_review" and "source_flagged" in d.reasons
    assert res.facts == ()


def test_sell_with_wash_sale_field_held_never_a_fact_1662():
    batch = normalize_activity_pages(
        [load_fixture("transactions/transactions_sell_with_wash_sale_field.json")],
        account_ref=CANARY_ACCOUNT_NUMBER,
    )
    evidence, _ = snaptrade_activity_evidence(batch.activities, ACCT)
    held = [e for e in evidence if e.flags == ("source_not_publishable",)]
    assert len(held) == 2 and len(evidence) == 3
    res = reconcile_activities(held, table())
    assert {d.discrepancy_class for d in res.decisions} == {"source_flagged"}
    assert res.facts == ()
