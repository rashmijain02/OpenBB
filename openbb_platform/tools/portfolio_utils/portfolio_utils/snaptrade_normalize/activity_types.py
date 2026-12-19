"""Data types and rule tables for the SnapTrade activity normalizer (FS-015).

Pure data: no I/O, no logging. Transaction description text is never stored
(``NormalizedActivity`` has no description field) and ``__repr__`` hides the
account, symbol and every amount, so records are safe in logs and tracebacks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from .types import CURRENCY_NOT_REPORTED, FX_RATE, MONEY, PRICE, UNITS

NORMALIZER_VERSION = "snaptrade-activities/1"
DEFAULT_SOURCE = "snaptrade"

# Decimal scales (FS-009 data-model.md) are defined once in ``types.py``; the
# (precision, scale) tuples below are kept for FS-015's public names.
MONEY_PRECISION = (MONEY.precision, MONEY.scale)
UNITS_PRECISION = (UNITS.precision, UNITS.scale)
PRICE_PRECISION = (PRICE.precision, PRICE.scale)
RATE_PRECISION = (FX_RATE.precision, FX_RATE.scale)
CCY_NOT_REPORTED = CURRENCY_NOT_REPORTED  # ISO "no currency"; never default to USD

# Lifecycle/status values.
STATUS_EFFECTIVE = "effective"
STATUS_SUPERSEDED = "superseded"
STATUS_CANCELLED = "cancelled"
STATUS_CONFLICT = "conflict"

# Outcomes of comparing a record with the prior revisions supplied by the caller.
OUTCOME_NEW = "new"
OUTCOME_REPLAY = "replay"
OUTCOME_CORRECTION = "correction"
OUTCOME_CONFLICT = "conflict"

KIND_UNKNOWN = "unknown"

# Coverage note and review flag: a wash-sale field rode on the record (#1662).
NOTE_WASH_SALE_FIELD = "wash_sale_field_unmodelled"

# Review flags that do NOT block publication (informational only).
NONBLOCKING_FLAGS = frozenset({"transfer_counterpart_unmatched"})

# provider-reported statuses that mean the record no longer takes effect.
CANCELLED_STATUSES = frozenset({"CANCELLED", "CANCELED", "VOID", "VOIDED"})


class ActivityNormalizationError(ValueError):
    """Structural input error. Messages carry positions and classes only."""


@dataclass(frozen=True)
class Rule:
    """How one provider type string is classified (versioned with the module)."""

    kind: str
    cash_sign: int = 0  # expected sign of cash effect: -1, 0 (any), +1
    qty_sign: int = 0  # expected sign of quantity effect
    income: bool = False
    performance_flow: bool = True
    lifecycle: str = "event"
    notes: tuple[str, ...] = ()
    quarantine: bool = False
    zero_cash: bool = False


RULES: dict[str, Rule] = {
    "BUY": Rule("buy", cash_sign=-1, qty_sign=1),
    "SELL": Rule("sell", cash_sign=1, qty_sign=-1),
    "DIVIDEND": Rule("dividend", cash_sign=1, income=True),
    "SUBSTITUTE_DIVIDEND": Rule("dividend", cash_sign=1, income=True),
    "INTEREST": Rule("interest", cash_sign=1, income=True),
    "FEE": Rule("fee", cash_sign=-1),
    "REI": Rule("reinvestment", cash_sign=-1, qty_sign=1),
    "REINVEST": Rule("reinvestment", cash_sign=-1, qty_sign=1),
    "REINVESTMENT": Rule("reinvestment", cash_sign=-1, qty_sign=1),
    "TRANSFER_IN": Rule("transfer_in", cash_sign=1, performance_flow=False),
    "CONTRIBUTION": Rule("transfer_in", cash_sign=1, performance_flow=False),
    "DEPOSIT": Rule("transfer_in", cash_sign=1, performance_flow=False),
    "TRANSFER_OUT": Rule("transfer_out", cash_sign=-1, performance_flow=False),
    "WITHDRAWAL": Rule("transfer_out", cash_sign=-1, performance_flow=False),
    "JOURNAL": Rule("journal", performance_flow=False),
    "SPLIT": Rule("split", zero_cash=True, notes=("split_units_are_provider_delta",)),
    "OPTION_EXPIRATION": Rule(
        "option_expiration", quarantine=True, notes=("option_lifecycle_quarantined",)
    ),
    "OPTION_ASSIGNMENT": Rule(
        "option_assignment", quarantine=True, notes=("option_lifecycle_quarantined",)
    ),
    "OPTION_EXERCISE": Rule(
        "option_exercise", quarantine=True, notes=("option_lifecycle_quarantined",)
    ),
    "REVERSAL": Rule("reversal", lifecycle="reversal"),
    "CANCEL": Rule("reversal", lifecycle="reversal"),
    "CANCELLATION": Rule("reversal", lifecycle="reversal"),
}

REVERSAL_TARGET_KEYS = (
    "reverses_transaction_id",
    "original_transaction_id",
    "related_transaction_id",
)


@dataclass(frozen=True)
class NormalizedActivity:
    """One normalized account activity revision. See ``activities`` for signs."""

    source: str
    account_masked: str
    identity_key: str
    identity_kind: str  # "provider_id" | "fingerprint"
    provider_activity_id: str | None
    occurrence_index: int
    original_type: str | None
    kind: str
    lifecycle: str
    cash_effect: Decimal | None
    cash_currency: str  # ISO code, or XXX when not reported
    quantity_effect: Decimal | None
    price: Decimal | None
    fee: Decimal | None
    fx_rate: Decimal | None
    event_date: date | None
    date_precision: str | None  # "date" | "datetime" | None
    event_time: str | None
    settlement_date: date | None
    instrument_kind: str | None
    instrument: dict[str, str] | None
    states: dict[str, str]
    income_effect: bool
    performance_flow: bool
    status: str
    revision: int
    outcome: str
    content_hash: str
    supersedes_content_hash: str | None = None
    superseded_by_content_hash: str | None = None
    reverses_identity_key: str | None = None
    review_flags: tuple[str, ...] = ()
    coverage_notes: tuple[str, ...] = ()
    normalizer_version: str = NORMALIZER_VERSION

    @property
    def publishable(self) -> bool:
        """False when the record must stay staged for review."""
        if self.status != STATUS_EFFECTIVE or self.kind == KIND_UNKNOWN:
            return False
        if any(f not in NONBLOCKING_FLAGS for f in self.review_flags):
            return False
        return not any(
            n in ("option_lifecycle_quarantined",) for n in self.coverage_notes
        )

    @property
    def counted_cash_effect(self) -> Decimal:
        """Cash effect that counts toward totals (zero unless effective)."""
        if self.status != STATUS_EFFECTIVE or self.cash_effect is None:
            return Decimal(0)
        return self.cash_effect

    @property
    def counted_quantity_effect(self) -> Decimal:
        """Quantity effect that counts toward totals (zero unless effective)."""
        if self.status != STATUS_EFFECTIVE or self.quantity_effect is None:
            return Decimal(0)
        return self.quantity_effect

    def __repr__(self) -> str:
        """Show ids, kind and revision only (privacy)."""
        return (
            f"NormalizedActivity(key={self.identity_key[:12]}, kind={self.kind}, "
            f"rev={self.revision}, status={self.status}, acct={self.account_masked})"
        )

    __str__ = __repr__


@dataclass(frozen=True)
class ActivityBatch:
    """Result of normalizing a set of pages; deterministic and order-free."""

    normalizer_version: str
    batch_hash: str
    activities: tuple[NormalizedActivity, ...]
    superseded: tuple[NormalizedActivity, ...]
    counts: dict[str, int]
    kind_counts: dict[str, int]
    unknown_types: tuple[str, ...]
    date_range: tuple[date, date] | None
    coverage_notes: tuple[str, ...] = field(default=())

    def __repr__(self) -> str:
        """Show counts and hash only (privacy)."""
        return (
            f"ActivityBatch(n={len(self.activities)}, hash={self.batch_hash[:12]}, "
            f"version={self.normalizer_version})"
        )

    __str__ = __repr__


Raw = dict[str, Any]
