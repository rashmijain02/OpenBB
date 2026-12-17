"""Regression tests for FS-027 review findings (#1568). Synthetic data only."""

# ruff: noqa: D103, D401, S311

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from decimal import Decimal

from portfolio_utils.portfolio_db.reconciliation import (
    OwnerDecision,
    reconcile_activities,
    reconcile_positions,
    snaptrade_activity_evidence,
    snaptrade_position_snapshot,
)
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.activities import normalize_activity_pages
from portfolio_utils.snaptrade_normalize.positions import (
    NormalizedPosition,
    PositionsSnapshot,
)

from .reconcile_helpers import ACCT, CUT, act, pos, snap, table
from .test_reconcile_adapters import _api_act, _instrument

CSV = "csv_import"
API = "snaptrade"
AUTO = {("acct-0001", "positions")}
AUTO_ACT = {("acct-0001", "activities")}


def _raw(**over):
    rec = {
        "transaction_id": "X-1",
        "type": "BUY",
        "date": "2026-06-15T00:00:00Z",
        "instrument": {"kind": "stock", "id": "i1", "symbol": "ZZZ"},
        "priced_in": {"kind": "cash", "code": "USD"},
        "amount": "-10.00",
        "price": "1",
        "units": "10",
        "fee": "0",
        "fx_rate": None,
    }
    rec.update(over)
    return rec


def _d(result, ref):
    (found,) = [d for d in result.decisions if d.candidate_ref == ref]
    return found


def test_same_batch_conflict_is_held_not_fatal():
    batch = normalize_activity_pages(
        [
            {
                "data": [
                    _raw(),
                    _raw(amount="-11.00"),
                    _raw(transaction_id="X-2", amount="-5.00"),
                ]
            }
        ],
        account_ref="A-1",
    )
    evidence, skipped = snaptrade_activity_evidence(batch.activities, ACCT)
    assert skipped == {} and len(evidence) == 3
    res = reconcile_activities(evidence, table(cutover=CUT), auto_approved=AUTO_ACT)
    held = [d for d in res.decisions if d.outcome == "needs_review"]
    assert len(held) == 2
    assert all("source_flagged" in d.reasons for d in held)
    assert len(res.facts) == 1  # only X-2 is processed
    assert {d.outcome for d in res.decisions if d not in held} == {"accepted"}


def _snapshot(rows, notes=()):
    positions = tuple(
        NormalizedPosition(
            account_id="remote-1",
            instrument=_instrument(),
            quantity=t.Amount(t.FieldState.VALUE, Decimal(q)),
            price=t.Amount(t.FieldState.VALUE, Decimal("100")),
            cost_basis=t.Amount(t.FieldState.NULL),
            currency="USD",
            cash_equivalent=False,
            notes=(),
        )
        for q in rows
    )
    return PositionsSnapshot(
        account_id="remote-1",
        as_of=datetime(2026, 6, 15, 21, 0, tzinfo=timezone.utc),
        positions=positions,
        is_verified_empty=False,
        notes=tuple(notes),
        normalizer_version="v",
        content_hash="c" * 64,
    )


def test_duplicate_instrument_rows_never_auto_accepted():
    note = t.CoverageNote(t.NOTE_DUPLICATE_INSTRUMENT_ROWS, "snaptrade:stock:inst-1")
    s = snaptrade_position_snapshot(
        _snapshot(["10", "5"], [note]),
        ACCT,
        t.Amount(t.FieldState.VALUE, Decimal("1500")),
    )
    assert len(s.positions) == 2
    assert len({p.fact_key for p in s.positions}) == 2
    res = reconcile_positions([s], table(cutover=CUT), auto_approved=AUTO)
    assert _d(res, s.snapshot_id).outcome == "needs_review"
    assert res.facts == ()


def test_dateless_activity_is_counted_skip():
    a = dataclasses.replace(_api_act(), event_date=None)
    evidence, skipped = snaptrade_activity_evidence([a], ACCT)
    assert evidence == () and skipped == {"missing_date": 1}


def test_dateless_correction_flags_review():
    old = dataclasses.replace(_api_act(), status="superseded")
    new = dataclasses.replace(_api_act(cash="13.00", rev=2), event_date=None)
    evidence, skipped = snaptrade_activity_evidence([old, new], ACCT)
    assert skipped == {} and len(evidence) == 2
    res = reconcile_activities(evidence, table(cutover=CUT), auto_approved=AUTO_ACT)
    live = [d for d in res.decisions if d.outcome == "needs_review"]
    assert len(live) == 1 and res.facts == ()


def test_incomplete_owner_accept_keeps_approved_csv_snapshot():
    c = snap(CSV, [pos(CSV, "a", "AAA", "10", "1000.00")])
    a = snap(API, [pos(API, "a", "AAA", "10", "1000.00")], complete=False)
    od = OwnerDecision("own-1", a.snapshot_id, a.content_hash, "accept")
    res = reconcile_positions([c, a], table(), owner_decisions=[od])
    assert _d(res, a.snapshot_id).outcome == "needs_review"
    assert _d(res, c.snapshot_id).outcome == "accepted"
    assert [f.source_kind for f in res.facts] == [CSV]


def test_null_quantity_is_not_zero_quantity():
    zero = act(CSV, "fp1", qty="0")
    null = act(API, "id1", qty=None)
    res = reconcile_activities([zero, null], table())
    d = _d(res, null.evidence_id)
    assert d.outcome == "needs_review" and "value_state_mismatch" in d.reasons


def test_owner_accept_on_api_duplicate_does_not_double_count():
    c, a = act(CSV, "fp1"), act(API, "id1")
    od = OwnerDecision("own-1", a.evidence_id, a.content_hash, "accept")
    res = reconcile_activities([c, a], table(), owner_decisions=[od])
    assert len(res.facts) == 1
    assert res.facts[0].primary_evidence_id == a.evidence_id
    assert _d(res, c.evidence_id).outcome == "accepted"
