"""Codec of the canonical read API (#1560): decimals, VSTATE, currency, cursors."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.read_api import codec
from portfolio_utils.portfolio_db.read_api.errors import InvalidCursor


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (Decimal("10.500000000000"), "10.500000000000"),
        (Decimal("0E-8"), "0.00000000"),
        (Decimal("-0.00000001"), "-0.00000001"),
        (Decimal("1E+3"), "1000"),
        (Decimal("12345678901234567.12345678"), "12345678901234567.12345678"),
    ],
)
def test_decimal_text_is_exact_and_never_exponent(raw, text):
    assert codec.decimal_text(raw) == text


@pytest.mark.parametrize("bad", [1.5, 2, "1.5", Decimal("NaN"), Decimal("Infinity")])
def test_decimal_text_refuses_non_decimal_or_non_finite(bad):
    with pytest.raises((TypeError, ValueError)):
        codec.decimal_text(bad)


def test_vstate_keeps_four_states_distinct():
    assert codec.vstate(Decimal("0E-8"), "value") == ("0.00000000", "value")
    assert codec.vstate(None, "null") == (None, "null")
    assert codec.vstate(None, "absent") == (None, "absent")
    assert codec.vstate(None, "unsupported") == (None, "unsupported")


def test_vstate_never_shows_a_value_unless_state_is_value():
    assert codec.vstate(Decimal("5"), "unsupported") == (None, "unsupported")


@pytest.mark.parametrize("bad", [(None, "value"), (Decimal("1"), "zero"), (None, "")])
def test_vstate_refuses_inconsistent_rows(bad):
    with pytest.raises(ValueError):
        codec.vstate(*bad)


def test_currency_unreported_is_xxx_never_usd():
    assert codec.currency(None) == "XXX"
    assert codec.currency("") == "XXX"
    assert codec.currency("   ") == "XXX"
    assert codec.currency("XXX") == "XXX"
    assert codec.currency("eur") == "EUR"


def test_timestamps_are_utc_qualified_and_dates_date_only():
    assert codec.instant(datetime(2026, 1, 2, 3, 4, 5, 6)) == (
        "2026-01-02T03:04:05.000006Z"
    )
    assert codec.instant(None) is None
    assert codec.day(date(2026, 1, 2)) == "2026-01-02"
    assert codec.day(None) is None


def test_to_utc_naive_requires_timezone():
    aware = datetime(2026, 1, 2, 5, 0, tzinfo=timezone.utc)
    assert codec.to_utc_naive(aware) == datetime(2026, 1, 2, 5, 0)
    with pytest.raises(ValueError):
        codec.to_utc_naive(datetime(2026, 1, 2))


def test_cursor_round_trip():
    token = codec.encode_cursor("positions|a", "gen-1", ["x", ""])
    assert codec.decode_cursor(token) == ("positions|a", "gen-1", ["x", ""])


@pytest.mark.parametrize(
    "token",
    [
        "not base64 !!",
        base64.urlsafe_b64encode(b"[1,2]").decode(),
        base64.urlsafe_b64encode(json.dumps({"v": 2}).encode()).decode(),
        base64.urlsafe_b64encode(
            json.dumps({"v": 1, "s": "a", "g": None, "a": [{"x": 1}]}).encode()
        ).decode(),
        "A" * 5000,
    ],
)
def test_bad_cursor_is_invalid_cursor(token):
    with pytest.raises(InvalidCursor):
        codec.decode_cursor(token)
