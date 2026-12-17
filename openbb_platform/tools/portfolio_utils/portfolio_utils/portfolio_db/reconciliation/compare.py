"""Semantic and arithmetic comparison of evidence (FS-027, #1568).

Semantic checks (instrument identity, kind, sign, currency, value state,
cash-equivalent ambiguity) are evaluated independently of the arithmetic
thresholds, so an arithmetic pass can never hide a semantic mismatch.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from portfolio_utils.snaptrade.normalize.types import CURRENCY_NOT_REPORTED, FieldState

from .thresholds import UnknownCurrencyError, cash_within_minor_unit, quantity_equal
from .types import Evidence, InstrumentRef

REL_SAME = "same"
REL_CONFLICT = "conflict"
REL_DIFFERENT = "different"

# Versioned kind equivalences across sources (CSV action -> API kind family).
KIND_EQUIVALENCE: dict[str, frozenset[str]] = {
    "dividend": frozenset({"dividend"}),
}

SEMANTIC_REASONS = frozenset(
    {
        "instrument_mismatch",
        "kind_mismatch",
        "sign_mismatch",
        "currency_mismatch",
        "value_state_mismatch",
        "missing_instrument",
        "cash_equivalent_ambiguous",
        "component_unvalued",
        "unknown_kind",
    }
)


def instrument_relation(a: InstrumentRef | None, b: InstrumentRef | None) -> str:
    """Return ``same``, ``conflict`` (same name, other identity) or ``different``."""
    if a is None or b is None:
        return REL_SAME if a is None and b is None else REL_CONFLICT
    ids_a, ids_b = dict(a.identifiers), dict(b.identifiers)
    shared = sorted(set(ids_a) & set(ids_b))
    sym_a = (a.symbol or "").strip().upper()
    sym_b = (b.symbol or "").strip().upper()
    kinds_conflict = a.kind is not None and b.kind is not None and a.kind != b.kind
    if shared:
        equal = [s for s in shared if ids_a[s] == ids_b[s]]
        if equal and len(equal) == len(shared):
            return REL_CONFLICT if kinds_conflict else REL_SAME
        if equal or (sym_a and sym_a == sym_b):
            return REL_CONFLICT
        return REL_DIFFERENT
    if sym_a and sym_a == sym_b:
        return REL_CONFLICT if kinds_conflict else REL_SAME
    return REL_DIFFERENT


def _sign(value: Decimal | None) -> int:
    if value is None or value == 0:
        return 0
    return 1 if value > 0 else -1


def _value(e: Evidence, attr: str) -> Decimal | None:
    amount = getattr(e, attr)
    return amount.value if amount.state is FieldState.VALUE else None


def kinds_equivalent(a: str, b: str) -> bool:
    """Exact kind match or a listed cross-source equivalence."""
    if a == b:
        return True
    return b in KIND_EQUIVALENCE.get(a, frozenset()) or a in KIND_EQUIVALENCE.get(
        b, frozenset()
    )


@dataclass(frozen=True)
class Comparison:
    """Reasons found comparing two evidence records (codes only)."""

    semantic: tuple[str, ...]
    arithmetic: tuple[str, ...]
    date_offset: bool

    @property
    def exact(self) -> bool:
        """No discrepancy of any kind."""
        return not (self.semantic or self.arithmetic or self.date_offset)


def _compare_values(a: Evidence, b: Evidence, attr: str, sem: set, ari: set) -> None:
    va, vb = _value(a, attr), _value(b, attr)
    name = "quantity" if attr == "quantity" else "cash"
    if va is None and vb is None:
        if getattr(a, attr).state != getattr(b, attr).state:
            sem.add("value_state_mismatch")
        return
    if va is None or vb is None:
        # Present on one side only: an unknown is never treated as zero.
        if (va or 0) != 0 or (vb or 0) != 0 or attr == "cash":
            sem.add("value_state_mismatch")
        return
    if _sign(va) and _sign(vb) and _sign(va) != _sign(vb):
        sem.add("sign_mismatch")
        return
    if attr == "quantity":
        if not quantity_equal(getattr(a, attr), getattr(b, attr)):
            ari.add(f"{name}_mismatch")
        return
    try:
        if not cash_within_minor_unit(va, vb, a.currency):
            ari.add(f"{name}_mismatch")
    except UnknownCurrencyError:
        sem.add("currency_mismatch")


def compare(a: Evidence, b: Evidence, *, compare_cash: bool = True) -> Comparison:
    """Compare two evidence records of the same resource."""
    sem: set[str] = set()
    ari: set[str] = set()
    if instrument_relation(a.instrument, b.instrument) != REL_SAME:
        sem.add("instrument_mismatch")
    if "unknown" in (a.kind, b.kind):
        sem.add("unknown_kind")
    elif not kinds_equivalent(a.kind, b.kind):
        sem.add("kind_mismatch")
    if a.currency != b.currency or CURRENCY_NOT_REPORTED in (a.currency, b.currency):
        sem.add("currency_mismatch")
    _compare_values(a, b, "quantity", sem, ari)
    if compare_cash and "currency_mismatch" not in sem:
        _compare_values(a, b, "cash", sem, ari)
    for e in (a, b):
        is_cash = e.instrument is not None and e.instrument.kind == "cash"
        if is_cash and e.cash_equivalent is None:
            sem.add("cash_equivalent_ambiguous")
    return Comparison(
        tuple(sorted(sem)), tuple(sorted(ari)), a.effective_date != b.effective_date
    )
