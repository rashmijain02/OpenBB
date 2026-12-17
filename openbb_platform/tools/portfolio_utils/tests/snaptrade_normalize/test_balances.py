"""Balances v2 normalizer (FS-014, #1555)."""

import copy
import dataclasses
from decimal import Decimal

import pytest
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.balances import normalize_balances

from ..snaptrade.isolation import CANARY_AMOUNT


def load(fixture_loader, name):
    """Load."""
    return normalize_balances(fixture_loader(f"balances_v2/{name}.json"))


@pytest.fixture
def raw(fixture_loader):
    """Raw."""
    return fixture_loader("balances_v2/balances_v2.json")


def test_per_currency_cash_separate_and_sorted(fixture_loader):
    """Per currency cash separate and sorted."""
    b = load(fixture_loader, "balances_v2")
    assert [(c.currency, c.amount.value) for c in b.cash.items] == [
        ("CAD", Decimal("200")),
        ("USD", Decimal("-250.10")),
    ]  # negative cash preserved
    assert b.net_value.value == Decimal("987654.321")
    assert b.net_value_currency == "USD"
    assert b.cash_or_margin == "margin"


def test_buying_power_never_cash(fixture_loader):
    """Buying power never cash."""
    b = load(fixture_loader, "balances_v2")
    assert len(b.buying_power.items) == 2
    assert {x.basis for x in b.buying_power.items} == {"settled", "margin"}
    cash_amounts = {c.amount.value for c in b.cash.items}
    assert Decimal("5000") not in cash_amounts
    assert Decimal("9999.99") not in cash_amounts
    assert b.margin_loans.items[0].amount.value == Decimal("250.10")


def test_no_cross_currency_total_api(fixture_loader):
    """No cross currency total api."""
    b = load(fixture_loader, "balances_v2")
    names = {f.name for f in dataclasses.fields(b)} | set(dir(b))
    assert not any("total" in n or "sum" in n for n in names)


def test_section_states_null_vs_empty_vs_missing(fixture_loader, raw):
    """Section states null vs empty vs missing."""
    b = load(fixture_loader, "balances_v2_disabled_connection_200")
    assert b.buying_power.state is t.FieldState.NULL and b.buying_power.items == ()
    assert b.margin_loans.state is t.FieldState.NULL
    m = copy.deepcopy(raw)
    del m["buying_power"]
    assert normalize_balances(m).buying_power.state is t.FieldState.ABSENT
    e = copy.deepcopy(raw)
    e["buying_power"] = []
    nb = normalize_balances(e).buying_power
    assert nb.state is t.FieldState.VALUE and nb.items == ()


def test_zero_balance_is_zero_not_null(fixture_loader):
    """Zero balance is zero not null."""
    b = load(fixture_loader, "balances_v2_nulls_and_zero")
    assert b.net_value.state is t.FieldState.VALUE and b.net_value.value == 0
    assert b.cash.items[0].amount.state is t.FieldState.VALUE
    assert b.cash.items[0].amount.value == 0
    assert b.cash_or_margin == "unknown"


def test_null_amount_distinct(raw):
    """Null amount distinct."""
    m = copy.deepcopy(raw)
    m["cash"][0]["amount"] = None
    b = normalize_balances(m)
    usd = [c for c in b.cash.items if c.currency == "USD"][0]
    assert usd.amount.state is t.FieldState.NULL


def test_unknown_currency_blocks_net_worth(fixture_loader):
    """Unknown currency blocks net worth."""
    b = load(fixture_loader, "balances_v2_cash_only_multicurrency")
    xxx = [c for c in b.cash.items if c.currency == "XXX"][0]
    assert xxx.currency_known is False
    assert b.blocks_net_worth_publication is True
    assert t.NOTE_UNKNOWN_CURRENCY in {n.code for n in b.notes}
    eur = [c for c in b.cash.items if c.currency == "EUR"][0]
    assert eur.amount.value == Decimal("200.000001") and eur.currency_known


def test_known_balances_do_not_block(fixture_loader):
    """Known balances do not block."""
    assert load(fixture_loader, "balances_v2").blocks_net_worth_publication is False


def test_malformed_currency_rejected(raw):
    """Malformed currency rejected."""
    m = copy.deepcopy(raw)
    m["cash"][0]["currency"] = "usd"
    with pytest.raises(t.NormalizationError):
        normalize_balances(m)


def test_duplicate_currency_not_merged(raw):
    """Duplicate currency not merged."""
    m = copy.deepcopy(raw)
    m["cash"].append({"currency": "USD", "amount": "1.00"})
    b = normalize_balances(m)
    assert len([c for c in b.cash.items if c.currency == "USD"]) == 2
    assert t.NOTE_DUPLICATE_CURRENCY_COMPONENT in {n.code for n in b.notes}


def test_stale_disabled_connection_keeps_as_of(fixture_loader):
    """Stale disabled connection keeps as of."""
    b = load(fixture_loader, "balances_v2_disabled_connection_200")
    assert b.as_of.month == 10


def test_freshness_required_and_overflow(raw):
    """Freshness required and overflow."""
    m = copy.deepcopy(raw)
    del m["data_freshness"]
    with pytest.raises(t.NormalizationError):
        normalize_balances(m)
    m = copy.deepcopy(raw)
    m["cash"][0]["amount"] = "9" * 17
    with pytest.raises(t.NormalizationError):
        normalize_balances(m)
    m = copy.deepcopy(raw)
    m["cash"][0]["amount"] = "1.123456789"
    with pytest.raises(t.NormalizationError):
        normalize_balances(m)


def test_hash_deterministic_order_independent_and_sensitive(raw):
    """Hash deterministic order independent and sensitive."""
    a = normalize_balances(raw)
    r = copy.deepcopy(raw)
    r["cash"].reverse()
    r["buying_power"].reverse()
    assert normalize_balances(r).content_hash == a.content_hash
    c = copy.deepcopy(raw)
    c["buying_power"][0]["basis"] = "other"
    assert normalize_balances(c).content_hash != a.content_hash
    assert a.normalizer_version == t.NORMALIZER_VERSION


def test_no_values_in_repr(raw):
    """No values in repr."""
    b = normalize_balances(raw)
    assert CANARY_AMOUNT not in repr(b) + str(b.cash)
    assert "5000" not in repr(b)
