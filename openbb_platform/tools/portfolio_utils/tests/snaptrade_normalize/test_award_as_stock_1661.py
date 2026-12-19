"""#1661: unvested award reported as kind stock.

Synthetic fixtures only (the pinned OpenAPI snapshot has neither shape; the
real wire shape is confirmed in the live pilot, AT-27).
"""

from decimal import Decimal

import pytest
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.positions import normalize_positions

ACCT = "00000000-0000-4000-8000-000000000101"
POS = "positions/positions_unvested_award_reported_as_stock.json"


@pytest.fixture
def snap(fixture_loader):
    """Positions: one settled stock, two awards reported as stock, one lookalike."""
    return normalize_positions(ACCT, fixture_loader(POS))


def _pos(snap, needle):
    (found,) = [
        p
        for p in snap.positions
        if needle in (p.instrument.description or "")
        or needle in (p.instrument.symbol or "")
    ]
    return found


# ---- #1661 ------------------------------------------------------------------


@pytest.mark.parametrize("needle", ["RSU AWARD", "CNRYE"])
def test_award_reported_as_stock_is_labelled_and_held(snap, needle):
    """Kind stock + award text (description or raw symbol): unsupported, noted."""
    p = _pos(snap, needle)
    assert p.instrument.kind == "stock"
    assert p.instrument.supported is False
    codes = {n.code for n in p.notes}
    assert t.NOTE_UNVESTED_AWARD_SUSPECTED in codes
    assert t.NOTE_UNSUPPORTED_INSTRUMENT in codes
    assert t.NOTE_UNVESTED_AWARD_SUSPECTED in {n.code for n in snap.notes}


def test_award_as_stock_quantity_kept_and_not_merged(snap):
    """Quantity stays as reported; identity stays separate from the holding."""
    (owned,) = [p for p in snap.positions if p.instrument.supported][:1]
    rsu = _pos(snap, "RSU AWARD")
    assert rsu.quantity.value == Decimal("40")
    assert rsu.instrument.identity_key != owned.instrument.identity_key


def test_plain_stock_and_lookalike_names_stay_supported(snap):
    """Word-boundary match: no false positive on substrings like PURSUIT."""
    look = _pos(snap, "PURSUIT")
    assert look.instrument.supported is True
    assert t.NOTE_UNVESTED_AWARD_SUSPECTED not in {n.code for n in look.notes}


def test_settled_holding_unchanged(snap):
    """The ordinary stock has no award note."""
    (owned,) = [p for p in snap.positions if p.instrument.identity_key.endswith("301")]
    assert owned.instrument.supported is True
    assert owned.notes == ()


def _one(fixture_loader, description, raw_symbol="CNRY"):
    """Normalize the settled-stock row with a changed description/raw symbol."""
    body = fixture_loader(POS)
    row = body["results"][0]
    row["instrument"]["description"] = description
    row["instrument"]["raw_symbol"] = raw_symbol
    body["results"] = [row]
    return normalize_positions(ACCT, body).positions[0]


@pytest.mark.parametrize("text", ["rsu grant", "Unvested Shares", "restricted stock"])
def test_award_text_match_is_case_insensitive(fixture_loader, text):
    """Lowercase or mixed-case award wording is still held."""
    assert _one(fixture_loader, text).instrument.supported is False


@pytest.mark.parametrize("text", ["BRSU HOLDINGS", "ESPPX CORP", "XUNVESTED CO"])
def test_award_text_needs_a_word_boundary_on_both_sides(fixture_loader, text):
    """Prefix and suffix lookalikes are not awards."""
    assert _one(fixture_loader, text).instrument.supported is True
