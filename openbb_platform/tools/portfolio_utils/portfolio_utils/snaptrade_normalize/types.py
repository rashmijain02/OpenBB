"""Shared types for the pure SnapTrade normalizers (FS-014, #1555).

Kept small and stable: other normalizers (activities, FS-015) import from here.
No I/O, no DB, no network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

NORMALIZER_VERSION = "snaptrade-normalize/1"


@dataclass(frozen=True)
class ScaleSpec:
    """A DECIMAL(precision, scale) target (FS-009 data-model section 1.1)."""

    precision: int
    scale: int


# FS-009 design values (specs/gh-1540-m1-offline-contract/data-model.md).
# Values with more fractional digits than ``scale`` or more integer digits than
# ``precision - scale`` are rejected, never rounded. Keep them in this one place.
MONEY = ScaleSpec(24, 8)  # cash amounts, values, basis totals, fees
UNITS = ScaleSpec(30, 12)  # quantities (signed)
PRICE = ScaleSpec(24, 10)  # per-unit prices
FX_RATE = ScaleSpec(24, 12)

# ISO 4217 "no currency": the currency was not reported. Never defaulted to USD.
CURRENCY_NOT_REPORTED = "XXX"


class _Missing:
    """Sentinel: the provider omitted the key (distinct from ``None``/``0``)."""

    _instance: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING = _Missing()


class FieldState(str, Enum):
    """Meaning of a provider field. Zero is ``VALUE`` with value ``0``."""

    VALUE = "value"  # a real value; ``0`` is a real zero
    NULL = "null"  # key present, value null: unknown / unavailable
    ABSENT = "absent"  # key omitted
    UNSUPPORTED = "unsupported"  # provider value cannot be represented


@dataclass(frozen=True)
class Amount:
    """An exact decimal or an explicit absence. ``value`` is hidden from repr."""

    state: FieldState
    value: Decimal | None = field(default=None, repr=False)

    @property
    def is_zero(self) -> bool:
        """True only for a present, zero value."""
        return self.state is FieldState.VALUE and self.value == 0


@dataclass(frozen=True)
class CoverageNote:
    """Why a record is partial. ``subject`` is a provider id, never a number."""

    code: str
    subject: str | None = None


NOTE_UNSUPPORTED_INSTRUMENT = "unsupported_instrument"
NOTE_UNVESTED_AWARD_SUSPECTED = "unvested_award_suspected"
NOTE_IDENTITY_UNRESOLVED = "identity_unresolved"
NOTE_CASH_EQUIVALENT_RECONCILE = "cash_equivalent_reconcile"
NOTE_TAX_LOTS_NOT_EMITTED = "tax_lots_not_emitted"
NOTE_DUPLICATE_INSTRUMENT_ROWS = "duplicate_instrument_rows"
NOTE_UNKNOWN_CURRENCY = "unknown_currency"
NOTE_DUPLICATE_CURRENCY_COMPONENT = "duplicate_currency_component"
NOTE_POSSIBLE_DUPLICATE_ACCOUNT = "possible_duplicate_account"
NOTE_INITIAL_SYNC_INCOMPLETE = "initial_sync_incomplete"
NOTE_HOLDINGS_UNAVAILABLE = "holdings_unavailable"
NOTE_CURRENCY_NOT_PROVIDED = "currency_not_provided"
NOTE_DUPLICATE_PROVIDER_ACCOUNT_ID = "duplicate_provider_account_id"


class NormalizationError(ValueError):
    """Payload cannot be normalized. Carries a field path, never a value."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"{reason}: {path}")
        self.path = path
        self.reason = reason
