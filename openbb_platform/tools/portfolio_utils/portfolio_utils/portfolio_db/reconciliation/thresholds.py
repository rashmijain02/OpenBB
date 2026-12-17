"""PRD 11.4 reconciliation thresholds, exact Decimal arithmetic (FS-027, #1568).

- Quantity compares at supplied precision: exact ``Decimal`` equality, no
  tolerance (so a missing fractional holding is never hidden).
- Same-currency cash compares to the currency's minor unit: equal when the
  absolute difference is *less than one* minor unit.
- Broker account value vs reconstructed components: review threshold is the
  larger of one reporting-currency unit or 0.01% of the absolute broker
  value; only a difference strictly greater than the threshold "crosses" it.

Passing these never overrides a semantic mismatch; the engine checks semantics
independently (see ``compare``). Floats are refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from .types import ReconciliationError

# ISO 4217 minor-unit exponents for currencies in scope. Unknown currency
# (including ``XXX`` = not reported) is never assumed to be 2 dp.
MINOR_UNIT_EXPONENT: dict[str, int] = {
    "USD": 2,
    "CAD": 2,
    "EUR": 2,
    "GBP": 2,
    "AUD": 2,
    "CHF": 2,
    "HKD": 2,
    "SGD": 2,
    "INR": 2,
    "MXN": 2,
    "JPY": 0,
    "KRW": 0,
}

ACCOUNT_VALUE_FRACTION = Decimal("0.0001")  # 0.01%
ACCOUNT_VALUE_FLOOR_UNITS = Decimal("1")  # one reporting-currency unit


class UnknownCurrencyError(ReconciliationError):
    """No minor unit is known for the currency."""


@dataclass(frozen=True)
class Thresholds:
    """Tunable matching window (not a PRD 11.4 tolerance)."""

    activity_date_window_days: int = 3


DEFAULT_THRESHOLDS = Thresholds()


def _require_decimal(*values: object) -> None:
    for v in values:
        if not isinstance(v, Decimal):
            raise TypeError("decimal_required")


def minor_unit(currency: str) -> Decimal:
    """One minor unit of ``currency`` (e.g. 0.01 USD)."""
    try:
        exp = MINOR_UNIT_EXPONENT[currency]
    except KeyError as exc:
        raise UnknownCurrencyError("unknown_currency_minor_unit") from exc
    return Decimal(1).scaleb(-exp)


def quantity_equal(a: Amount, b: Amount) -> bool:
    """Exact equality of two present quantities; absent/null never proves equal."""
    if a.state is not FieldState.VALUE or b.state is not FieldState.VALUE:
        return False
    _require_decimal(a.value, b.value)
    return a.value == b.value


def cash_within_minor_unit(a: Decimal, b: Decimal, currency: str) -> bool:
    """Return True when ``|a - b|`` is below one minor unit of ``currency``."""
    _require_decimal(a, b)
    return abs(a - b) < minor_unit(currency)


def account_value_threshold(account_value: Decimal, currency: str) -> Decimal:
    """``max(1 unit, 0.01% * |account_value|)`` in the reporting currency."""
    _require_decimal(account_value)
    minor_unit(currency)  # the reporting currency must be known
    return max(ACCOUNT_VALUE_FLOOR_UNITS, abs(account_value) * ACCOUNT_VALUE_FRACTION)


def account_value_within(
    broker_value: Decimal, reconstructed: Decimal, currency: str
) -> bool:
    """Return True unless the difference crosses (exceeds) the threshold."""
    _require_decimal(broker_value, reconstructed)
    threshold = account_value_threshold(broker_value, currency)
    return abs(broker_value - reconstructed) <= threshold


def tolerance_record(currency: str) -> tuple[tuple[str, str], ...]:
    """Tolerance description stored with a decision (no values)."""
    exp = MINOR_UNIT_EXPONENT.get(currency)
    return (
        ("account_value", "max(1_unit,0.0001*abs(value))"),
        ("cash", "lt_minor_unit" if exp is not None else "unknown_currency"),
        ("quantity", "exact"),
    )
