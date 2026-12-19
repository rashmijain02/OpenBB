"""#1662: wash-sale field carried on a SELL.

Synthetic fixtures only (the pinned OpenAPI snapshot has neither shape; the
real wire shape is confirmed in the live pilot, AT-27).
"""

from decimal import Decimal

import pytest
from portfolio_utils.snaptrade_normalize import activities as act

from ..snaptrade.isolation import CANARY_ACCOUNT_NUMBER

TX = "transactions/transactions_sell_with_wash_sale_field.json"


@pytest.fixture
def batch(fixture_loader):
    """Three SELLs: wash field with amount, wash field null, plain."""
    return act.normalize_activity_pages(
        [fixture_loader(TX)], account_ref=CANARY_ACCOUNT_NUMBER
    )


def _tx(batch, pid):
    (found,) = [a for a in batch.activities if a.provider_activity_id == pid]
    return found


# ---- #1662 ------------------------------------------------------------------


def test_sell_with_wash_sale_amount_is_noted_and_held(batch):
    """Field present with an amount: coverage note + review flag, not publishable."""
    a = _tx(batch, "CANARY-TX-0031")
    assert a.kind == "sell"
    assert "wash_sale_field_unmodelled" in a.coverage_notes
    assert "wash_sale_field_unmodelled" in a.review_flags
    assert a.publishable is False
    assert a.states["wash_sale_disallowed_loss"] == "present"


def test_sell_with_null_wash_sale_field_is_still_noted(batch):
    """A present-but-null field is distinct from absent and from zero."""
    a = _tx(batch, "CANARY-TX-0032")
    assert a.publishable is False
    assert a.states["wash_sale_disallowed_loss"] == "null"


def test_plain_sell_unchanged(batch):
    """No wash field: no note, still publishable, no state entry."""
    a = _tx(batch, "CANARY-TX-0033")
    assert a.publishable is True
    assert a.review_flags == () and a.coverage_notes == ()
    assert "wash_sale_disallowed_loss" not in a.states


def test_wash_sale_amount_is_not_kept_or_derived(batch):
    """No tax fact is fabricated: the amount appears nowhere on the record."""
    a = _tx(batch, "CANARY-TX-0031")
    assert a.cash_effect == Decimal("800.00")
    assert "100.00" not in repr(a) and "100" not in str(a.states.values())


def test_wash_field_changes_content_hash(batch, fixture_loader):
    """Presence of the field is part of the content hash."""
    a, c = _tx(batch, "CANARY-TX-0031"), _tx(batch, "CANARY-TX-0033")
    assert a.content_hash != c.content_hash
