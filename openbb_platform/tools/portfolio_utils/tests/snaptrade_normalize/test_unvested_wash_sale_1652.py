"""AT-13 (#1652): unknown wash-sale adjustment and unvested stock-plan awards.

Synthetic fixtures only. The normalizers never invent a tax fact (a wash-sale
adjustment) or a settled holding (an unvested award): both stay labelled.
"""

import dataclasses
from decimal import Decimal

import pytest
from portfolio_utils.snaptrade_normalize import (
    activities as act,
    types as t,
)
from portfolio_utils.snaptrade_normalize.positions import normalize_positions

from ..snaptrade.isolation import CANARY_ACCOUNT_NUMBER

ACCT = "00000000-0000-4000-8000-000000000101"
WASH = "transactions/transactions_unknown_wash_sale.json"
PLAN = "positions/positions_unvested_stock_plan.json"


@pytest.fixture
def wash_batch(fixture_loader):
    """Normalize a batch holding a loss sale and an unknown wash-sale adjustment."""
    return act.normalize_activity_pages(
        [fixture_loader(WASH)], account_ref=CANARY_ACCOUNT_NUMBER
    )


@pytest.fixture
def plan_snap(fixture_loader):
    """Normalize positions: one settled holding and two unvested awards."""
    return normalize_positions(ACCT, fixture_loader(PLAN))


def _by_pid(batch, pid):
    (found,) = [a for a in batch.activities if a.provider_activity_id == pid]
    return found


# ---- unknown wash-sale adjustment -------------------------------------------


def test_wash_sale_adjustment_is_unknown_labelled_not_publishable(wash_batch):
    """The adjustment is never classified and never publishable."""
    adj = _by_pid(wash_batch, "CANARY-TX-0022")
    assert adj.kind == "unknown"
    assert adj.original_type == "WASH_SALE_ADJUSTMENT"
    assert "unknown_type:WASH_SALE_ADJUSTMENT" in adj.coverage_notes
    assert adj.publishable is False
    assert wash_batch.unknown_types == ("WASH_SALE_ADJUSTMENT",)


def test_wash_sale_adjustment_not_a_trade_income_or_flow(wash_batch):
    """It is not turned into a buy/sell, income or a performance-neutral flow."""
    adj = _by_pid(wash_batch, "CANARY-TX-0022")
    assert adj.kind not in ("buy", "sell", "dividend", "interest", "fee")
    assert adj.income_effect is False
    assert adj.lifecycle == "event"
    assert "unknown" in wash_batch.kind_counts


def test_loss_sale_stays_plain_sell_without_derived_tax_fact(wash_batch):
    """The loss sale keeps provider signs; no gain/loss or wash field is invented."""
    sell = _by_pid(wash_batch, "CANARY-TX-0021")
    assert sell.kind == "sell" and sell.publishable is True
    assert sell.cash_effect == Decimal("800.00")
    assert sell.quantity_effect == Decimal("-10")
    names = {f.name for f in dataclasses.fields(sell)}
    assert not any(k in n for n in names for k in ("wash", "gain", "loss", "tax"))


def test_wash_sale_adjustment_hash_stable(fixture_loader, wash_batch):
    """Re-normalizing is deterministic."""
    again = act.normalize_activity_pages(
        [fixture_loader(WASH)], account_ref=CANARY_ACCOUNT_NUMBER
    )
    assert again.batch_hash == wash_batch.batch_hash


# ---- unvested stock-plan awards ---------------------------------------------


def _award(plan_snap, needle):
    (found,) = [
        p for p in plan_snap.positions if needle in (p.instrument.description or "")
    ]
    return found


def test_unvested_awards_are_unsupported_and_flagged(plan_snap):
    """Awards are kept visible but labelled as unsupported instruments."""
    for needle in ("RSU AWARD", "ESPP UNVESTED"):
        p = _award(plan_snap, needle)
        assert p.instrument.supported is False
        assert t.NOTE_UNSUPPORTED_INSTRUMENT in {n.code for n in p.notes}
    assert t.NOTE_UNSUPPORTED_INSTRUMENT in {n.code for n in plan_snap.notes}


def test_unvested_awards_do_not_merge_with_the_settled_holding(plan_snap):
    """Same issuer, separate identity: awards never add to the owned shares."""
    (owned,) = [p for p in plan_snap.positions if p.instrument.supported]
    assert owned.quantity.value == Decimal("10")
    keys = {p.instrument.identity_key for p in plan_snap.positions}
    assert len(keys) == 3
    rsu = _award(plan_snap, "RSU AWARD")
    assert rsu.instrument.kind == "other"
    assert rsu.instrument.identity_key != owned.instrument.identity_key
    assert rsu.quantity.value == Decimal("40")  # kept as reported, not summed in


def test_unvested_award_missing_price_and_basis_not_zero(plan_snap):
    """Null price/basis on an award stays null, never zero."""
    espp = _award(plan_snap, "ESPP UNVESTED")
    assert espp.price.state is t.FieldState.NULL
    assert espp.cost_basis.state is t.FieldState.NULL
