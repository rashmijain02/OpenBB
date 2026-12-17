"""Position / instrument normalizer (FS-014, #1555)."""

import copy
import dataclasses
from decimal import Decimal

import pytest
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.positions import normalize_positions

from ..snaptrade.isolation import CANARY_AMOUNT

ACCT = "00000000-0000-4000-8000-000000000101"


@pytest.fixture
def raw(fixture_loader):
    """Raw."""
    return fixture_loader("positions/positions_all.json")


@pytest.fixture
def snap(raw):
    """Snap."""
    return normalize_positions(ACCT, raw)


def by_desc(snap, needle):
    """By desc."""
    return [p for p in snap.positions if needle in (p.instrument.description or "")]


def test_counts_and_version(snap):
    """Counts and version."""
    assert len(snap.positions) == 10
    assert snap.normalizer_version == t.NORMALIZER_VERSION
    assert snap.is_verified_empty is False
    assert snap.as_of.isoformat() == "2026-12-15T21:00:00+00:00"


def test_high_precision_units_exact(snap):
    """High precision units exact."""
    p = by_desc(snap, "CANARY SYNTHETIC CORP")
    withunits = [x for x in p if x.quantity.state is t.FieldState.VALUE][0]
    assert withunits.quantity.value == Decimal("10.000000001")
    assert withunits.price.value == Decimal("98765.4321")


def test_zero_null_missing_not_collapsed(snap):
    """Zero null missing not collapsed."""
    zero = by_desc(snap, "MUTUAL FUND")[0]
    assert zero.quantity.state is t.FieldState.VALUE and zero.quantity.value == 0
    unsupported = by_desc(snap, "WORKPLACE")[0]
    assert unsupported.quantity.state is t.FieldState.NULL
    missing = [
        x
        for x in by_desc(snap, "CANARY SYNTHETIC CORP")
        if x.quantity.state is t.FieldState.ABSENT
    ]
    assert len(missing) == 1
    assert missing[0].price.state is t.FieldState.ABSENT
    bond = by_desc(snap, "4.25%")[0]
    assert bond.price.state is t.FieldState.NULL
    assert bond.quantity.value == Decimal("-5")  # short kept, sign preserved


def test_same_ticker_different_instruments_keep_distinct_identity(snap):
    """Same ticker different instruments keep distinct identity."""
    stock = by_desc(snap, "CANARY SYNTHETIC CORP")[0]
    etf = by_desc(snap, "ETF")[0]
    assert stock.instrument.symbol == etf.instrument.symbol == "CNRYX"
    assert stock.instrument.identity_key != etf.instrument.identity_key
    assert "CNRYX" not in stock.instrument.identity_key
    assert "CNRYX" not in etf.instrument.identity_key
    assert etf.instrument.identity_key != stock.instrument.identity_key
    assert ("figi", "BBG000CANARY") in etf.instrument.identifiers
    assert etf.instrument.identity_key.startswith("snaptrade:etf:")


def test_identity_uses_kind_and_provider_id(snap):
    """Identity uses kind and provider id."""
    stock = by_desc(snap, "CANARY SYNTHETIC CORP")[0]
    assert stock.instrument.identity_key == (
        "snaptrade:stock:00000000-0000-4000-8000-000000000301"
    )
    cash = [p for p in snap.positions if p.instrument.kind == "cash"]
    assert {c.instrument.identity_key for c in cash} == {
        "snaptrade:cash:USD",
        "snaptrade:cash:CAD",
    }


def test_identity_ignores_ticker_text_change(raw):
    """Identity ignores ticker text change."""
    changed = copy.deepcopy(raw)
    changed["results"][0]["instrument"]["symbol"] = "RENAMED"
    a = normalize_positions(ACCT, raw)
    b = normalize_positions(ACCT, changed)
    ka = {p.instrument.identity_key for p in a.positions}
    kb = {p.instrument.identity_key for p in b.positions}
    assert ka == kb


def test_cusip_isin_identifiers_kept(raw):
    """Cusip isin identifiers kept."""
    changed = copy.deepcopy(raw)
    ins = changed["results"][0]["instrument"]
    ins["cusip"] = "123456789"
    ins["isin"] = "US1234567890"
    snap = normalize_positions(ACCT, changed)
    p = [
        x
        for x in by_desc(snap, "CANARY SYNTHETIC CORP")
        if x.quantity.state is t.FieldState.VALUE
    ][0]
    assert ("cusip", "123456789") in p.instrument.identifiers
    assert ("isin", "US1234567890") in p.instrument.identifiers
    assert list(p.instrument.identifiers) == sorted(p.instrument.identifiers)


def test_no_id_no_identifier_flagged_unresolved(raw):
    """No id no identifier flagged unresolved."""
    changed = copy.deepcopy(raw)
    del changed["results"][1]["instrument"]["id"]
    changed["results"][1]["instrument"]["figi_instrument"] = None
    snap = normalize_positions(ACCT, changed)
    etf = by_desc(snap, "ETF")[0]
    assert etf.instrument.identity_key is None
    assert t.NOTE_IDENTITY_UNRESOLVED in {n.code for n in etf.notes}


def test_unsupported_instruments_kept_with_coverage_note(snap):
    """Unsupported instruments kept with coverage note."""
    for needle in ("WORKPLACE", "4.25%", "CALL"):
        p = by_desc(snap, needle)[0]
        assert p.instrument.supported is False
        assert t.NOTE_UNSUPPORTED_INSTRUMENT in {n.code for n in p.notes}
    for needle in ("CANARY SYNTHETIC CORP", "ETF", "MUTUAL FUND"):
        assert by_desc(snap, needle)[0].instrument.supported is True
    assert t.NOTE_UNSUPPORTED_INSTRUMENT in {n.code for n in snap.notes}


def test_option_contract_terms_and_underlying(snap):
    """Option contract terms and underlying."""
    opt = by_desc(snap, "CALL")[0]
    assert opt.instrument.option is not None
    assert opt.instrument.option.multiplier == Decimal("100")
    assert opt.instrument.option.strike == Decimal("100")
    assert opt.instrument.option.expiration_date == "2027-01-15"
    assert opt.instrument.option.underlying_identity_key == (
        "snaptrade:stock:00000000-0000-4000-8000-000000000301"
    )


def test_cash_equivalent_flagged_not_removed(snap):
    """Cash equivalent flagged not removed."""
    core = by_desc(snap, "CORE SWEEP")[0]
    assert core.cash_equivalent is True
    assert t.NOTE_CASH_EQUIVALENT_RECONCILE in {n.code for n in core.notes}
    usd_cash = [
        p for p in snap.positions if p.instrument.identity_key == "snaptrade:cash:USD"
    ][0]
    assert usd_cash.quantity.value == Decimal("1500.25")


def test_cost_basis_aggregate_only_never_a_lot(snap):
    """Cost basis aggregate only never a lot."""
    stock = [
        p
        for p in by_desc(snap, "CANARY SYNTHETIC CORP")
        if p.quantity.state is t.FieldState.VALUE
    ][0]
    # aggregate basis, not the sum of the lots (540000.00 + 447654.321 != aggregate)
    assert stock.cost_basis.value == Decimal("987654.321")
    names = {f.name for f in dataclasses.fields(stock)}
    assert not any("lot" in n for n in names)
    assert t.NOTE_TAX_LOTS_NOT_EMITTED in {n.code for n in stock.notes}
    assert "CANARY-LOT" not in repr(snap) + str(snap.canonical())


def test_missing_cost_basis_is_missing_not_zero(raw):
    """Missing cost basis is missing not zero."""
    changed = copy.deepcopy(raw)
    del changed["results"][1]["cost_basis"]
    etf = by_desc(normalize_positions(ACCT, changed), "ETF")[0]
    assert etf.cost_basis.state is t.FieldState.ABSENT


def test_empty_complete_account_explicit(fixture_loader):
    """Empty complete account explicit."""
    snap = normalize_positions(
        ACCT, fixture_loader("positions/positions_empty_complete.json")
    )
    assert snap.positions == ()
    assert snap.is_verified_empty is True


def test_missing_results_not_treated_as_empty(raw):
    """Missing results not treated as empty."""
    bad = copy.deepcopy(raw)
    del bad["results"]
    with pytest.raises(t.NormalizationError):
        normalize_positions(ACCT, bad)


def test_missing_freshness_rejected(raw):
    """Missing freshness rejected."""
    bad = copy.deepcopy(raw)
    del bad["data_freshness"]
    with pytest.raises(t.NormalizationError):
        normalize_positions(ACCT, bad)


def test_overflow_and_precision_rejected(raw):
    """Overflow and precision rejected."""
    for field, value in (("units", "1" + "0" * 18), ("price", "1.12345678901")):
        bad = copy.deepcopy(raw)
        bad["results"][1][field] = value
        with pytest.raises(t.NormalizationError):
            normalize_positions(ACCT, bad)
    bad = copy.deepcopy(raw)
    bad["results"][1]["units"] = "0.1234567890123"  # 13 dp > units scale 12
    with pytest.raises(t.NormalizationError):
        normalize_positions(ACCT, bad)


def test_float_amount_rejected(raw):
    """Float amount rejected."""
    bad = copy.deepcopy(raw)
    bad["results"][1]["units"] = 2.5
    with pytest.raises(t.NormalizationError):
        normalize_positions(ACCT, bad)


def test_disabled_connection_stale_200_keeps_old_as_of(fixture_loader):
    """Disabled connection stale 200 keeps old as of."""
    snap = normalize_positions(
        ACCT, fixture_loader("positions/positions_disabled_connection_200.json")
    )
    assert snap.as_of.year == 2026 and snap.as_of.month == 10


def test_deterministic_hash_order_independent(raw):
    """Deterministic hash order independent."""
    a = normalize_positions(ACCT, raw)
    shuffled = copy.deepcopy(raw)
    shuffled["results"].reverse()
    b = normalize_positions(ACCT, shuffled)
    assert a.content_hash == b.content_hash
    assert a.positions == b.positions
    assert normalize_positions(ACCT, raw).content_hash == a.content_hash


def test_hash_sensitive_to_quantity_and_account(raw):
    """Hash sensitive to quantity and account."""
    base = normalize_positions(ACCT, raw).content_hash
    bad = copy.deepcopy(raw)
    bad["results"][1]["units"] = "2.6"
    assert normalize_positions(ACCT, bad).content_hash != base
    assert normalize_positions("other-acct", raw).content_hash != base


def test_hash_ignores_numeric_representation(raw):
    """Hash ignores numeric representation."""
    other = copy.deepcopy(raw)
    other["results"][1]["units"] = "2.50"
    assert normalize_positions(ACCT, other).content_hash == (
        normalize_positions(ACCT, raw).content_hash
    )


def test_no_financial_values_in_repr(snap):
    """No financial values in repr."""
    text = repr(snap) + str(snap.positions[0]) + repr(snap.positions[0].instrument)
    assert CANARY_AMOUNT not in text
    assert "98765.4321" not in text
    assert "10.000000001" not in text


def test_error_message_has_no_value(raw):
    """Error message has no value."""
    bad = copy.deepcopy(raw)
    bad["results"][1]["units"] = "5555.1234567890123"
    with pytest.raises(t.NormalizationError) as ei:
        normalize_positions(ACCT, bad)
    assert "5555" not in str(ei.value)


def test_instrument_repr_hides_symbol_and_description():
    """NormalizedInstrument repr must not leak symbol/description."""
    from portfolio_utils.snaptrade_normalize.positions import NormalizedInstrument

    inst = NormalizedInstrument(
        identity_key="k",
        provider_instrument_id="p",
        kind="stock",
        identifiers=(),
        symbol="CANARYSYM",
        description="CANARYDESC",
        exchange=None,
        currency="USD",
        supported=True,
    )
    assert "CANARYSYM" not in repr(inst) and "CANARYDESC" not in repr(inst)
