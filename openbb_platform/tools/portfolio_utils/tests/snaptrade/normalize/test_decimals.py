"""Decimal parsing, scale limits and field states (FS-014, #1555)."""

from decimal import Decimal

import pytest
from portfolio_utils.snaptrade.normalize import types as t
from portfolio_utils.snaptrade.normalize._common import parse_amount

SPEC = t.MONEY


def test_string_parses_to_exact_decimal():
    """String parses to exact decimal."""
    a = parse_amount("10.000000001", t.UNITS, "units")
    assert a.state is t.FieldState.VALUE
    assert a.value == Decimal("10.000000001")


def test_zero_null_missing_are_distinct():
    """Zero null missing are distinct."""
    zero = parse_amount("0", SPEC, "x")
    null = parse_amount(None, SPEC, "x")
    missing = parse_amount(t.MISSING, SPEC, "x")
    assert zero.state is t.FieldState.VALUE and zero.value == 0
    assert null.state is t.FieldState.NULL and null.value is None
    assert missing.state is t.FieldState.ABSENT and missing.value is None
    assert len({zero, null, missing}) == 3


def test_float_rejected():
    """Float rejected."""
    with pytest.raises(t.NormalizationError):
        parse_amount(1.5, SPEC, "x")


def test_bool_rejected():
    """Bool rejected."""
    with pytest.raises(t.NormalizationError):
        parse_amount(True, SPEC, "x")


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-inf", "1e3", "abc", "", " 1"])
def test_non_plain_decimal_rejected(bad):
    """Non plain decimal rejected."""
    with pytest.raises(t.NormalizationError):
        parse_amount(bad, SPEC, "x")


def test_excess_scale_rejected():
    """Excess scale rejected."""
    with pytest.raises(t.NormalizationError):
        parse_amount("1.123456789", SPEC, "x")


def test_trailing_zeros_beyond_scale_are_exact_and_accepted():
    """Trailing zeros beyond scale are exact and accepted."""
    a = parse_amount("1.1234567800", SPEC, "x")
    assert a.value == Decimal("1.12345678")


def test_integer_overflow_rejected():
    """Integer overflow rejected."""
    ok = "9" * 16  # 24 - 8 integer digits
    assert parse_amount(ok, SPEC, "x").value == Decimal(ok)
    with pytest.raises(t.NormalizationError):
        parse_amount("9" * 17, SPEC, "x")


def test_decimal_input_allowed_and_negative_kept():
    """Decimal input allowed and negative kept."""
    assert parse_amount(Decimal("-4800.00"), SPEC, "x").value == Decimal("-4800")


def test_error_never_leaks_value():
    """Error never leaks value."""
    with pytest.raises(t.NormalizationError) as ei:
        parse_amount("987654.3219999999999", SPEC, "units")
    assert "987654" not in str(ei.value) and "987654" not in repr(ei.value)
    assert "units" in str(ei.value)


def test_amount_repr_hides_value():
    """Amount repr hides value."""
    a = parse_amount("987654.321", SPEC, "x")
    assert "987654" not in repr(a)


def test_scale_constants_named():
    """Scale constants named."""
    assert (t.MONEY.precision, t.MONEY.scale) == (24, 8)
    assert (t.UNITS.precision, t.UNITS.scale) == (30, 12)
    assert (t.PRICE.precision, t.PRICE.scale) == (24, 10)
    assert (t.FX_RATE.precision, t.FX_RATE.scale) == (24, 12)
    assert t.CURRENCY_NOT_REPORTED == "XXX"


def test_decimal_input_over_28_digits_scale_checked():
    """Exact-tuple digit check: no rounding by the default context."""
    with pytest.raises(t.NormalizationError):
        parse_amount(Decimal("1." + "0" * 40 + "1"), t.MONEY, "x")


def test_units_with_many_integer_digits_no_raw_invalid_operation():
    """UNITS allows 18 integer digits; quantize must not raise raw errors."""
    a = parse_amount("123456789012345678.5", t.UNITS, "x")
    assert a.value == Decimal("123456789012345678.5")
    with pytest.raises(t.NormalizationError):
        parse_amount("1234567890123456789", t.UNITS, "x")
    with pytest.raises(t.NormalizationError):
        parse_amount(Decimal("1E+500"), t.UNITS, "x")
