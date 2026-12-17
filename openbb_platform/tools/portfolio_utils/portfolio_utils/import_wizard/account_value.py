"""Source-aware account value for net worth (#1572, FS-031).

One brokerage account can be described by more than one accepted source (the
legacy CSV positions, a reviewed CSV import, SnapTrade balances and positions).
:func:`resolve` picks exactly one source and values the account from it under
PRD sec 10 "Cash and account value" (FR-021, FR-036, AT-11, SC-005):

* **One source per account.** The preferred source family comes from the
  effective-dated precedence (#1568); without one, a single family needs no
  choice and CSV wins before cutover (PRD 11.3 default). An explicitly
  preferred source with no facts is unknown, never silently replaced by the
  other source. Two sources of the same family are ambiguous.
* **Broker net value when verified.** A ``net_value`` in a known currency is the
  account value only when its meaning, currency and date are verified
  (``net_value_verified``). It is never added to holdings or cash.
* **Components otherwise**: cash (negative allowed) + holdings - margin loans,
  all at the same as-of. Buying power is never counted.
* **Core sweep counted once.** A cash-equivalent position with
  ``counted_in_cash='yes'`` is already inside cash and is skipped; ``'no'`` is
  counted as a holding; ``'unresolved'`` blocks.
* **Blockers** (unknown currency, unclassified or duplicate component, missing
  value, unresolved sweep, ambiguous margin, mixed as-of, missing FX, ...) give
  no total and block unattended publication for that account. Nothing missing
  becomes zero; zero, null, absent and unsupported stay distinct.
* Currencies stay separate (:attr:`AccountValue.by_currency`). A consolidated
  total converts with an :class:`FxRate` whose rate, source and date are
  returned for display. Arithmetic is exact :class:`~decimal.Decimal`.

Pure: no I/O, no logging, no network. Reader-side code; it uses the pure
``snaptrade_normalize`` types and never the worker adapter.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext

from portfolio_utils.snaptrade_normalize.types import (
    CURRENCY_NOT_REPORTED,
    Amount,
    FieldState,
)

REPORTING_CURRENCY = "USD"
UNKNOWN_CURRENCIES = frozenset({CURRENCY_NOT_REPORTED})
FAMILY_CSV, FAMILY_SNAPTRADE, FAMILY_MANUAL = "csv", "snaptrade", "manual"
SOURCE_FAMILY = {
    "snaptrade": FAMILY_SNAPTRADE,
    "csv_import": FAMILY_CSV,
    "csv_legacy": FAMILY_CSV,
    "manual": FAMILY_MANUAL,
}
FAMILIES = frozenset(SOURCE_FAMILY.values())
COUNTED_IN_CASH = ("yes", "no", "unresolved")
SIGN_CONVENTIONS = ("asset_positive", "liability_positive")

NET_VALUE, CASH, BUYING_POWER = "net_value", "cash", "buying_power"
MARGIN_LOANS = "margin.loan_balances"
KNOWN_COMPONENTS = frozenset({NET_VALUE, CASH, BUYING_POWER, MARGIN_LOANS})

METHOD_NET_VALUE, METHOD_COMPONENTS, METHOD_HOLDINGS = (
    "net_value",
    "components",
    "holdings",
)

# blocker codes (stable; shown in coverage, never carry values)
UNKNOWN_CURRENCY = "unknown_currency"
UNCLASSIFIED_COMPONENT = "unclassified_component"
DUPLICATE_COMPONENT = "duplicate_component"
COMPONENT_UNAVAILABLE = "component_unavailable"
HOLDING_VALUE_UNAVAILABLE = "holding_value_unavailable"
SWEEP_UNRESOLVED = "sweep_unresolved"
MARGIN_OVERLAP = "margin_overlap_unresolved"
MIXED_AS_OF = "mixed_as_of"
FX_MISSING = "fx_missing"
AMBIGUOUS_SOURCE = "ambiguous_source"
PREFERRED_SOURCE_MISSING = "preferred_source_missing"
PRECEDENCE_UNRESOLVED = "source_precedence_unresolved"
NO_FACTS = "no_facts"

_EXACT_PREC = 96  # MONEY(24,8) x FX(24,12) and sums stay exact


@dataclass(frozen=True)
class BalanceFact:
    """One balance component in one currency (a canonical ``balances`` row)."""

    component: str
    currency: str
    amount: Amount
    sign_convention: str = "asset_positive"

    def __post_init__(self) -> None:
        """Refuse shapes the resolver cannot interpret."""
        if self.sign_convention not in SIGN_CONVENTIONS:
            raise ValueError("invalid sign_convention")
        _check_amount(self.amount)

    @property
    def signed(self) -> Decimal | None:
        """Contribution in asset-positive terms; None unless a real value."""
        if self.amount.state is not FieldState.VALUE or self.amount.value is None:
            return None
        value = self.amount.value
        return -value if self.sign_convention == "liability_positive" else value


@dataclass(frozen=True)
class HoldingFact:
    """One position's reported market value (a canonical ``position_snapshots`` row)."""

    instrument_id: str
    currency: str
    market_value: Amount
    cash_equivalent: bool | None = None
    counted_in_cash: str = "unresolved"

    def __post_init__(self) -> None:
        """Refuse shapes the resolver cannot interpret."""
        if self.counted_in_cash not in COUNTED_IN_CASH:
            raise ValueError("invalid counted_in_cash")
        if self.cash_equivalent not in (None, True, False):
            raise ValueError("invalid cash_equivalent")
        _check_amount(self.market_value)


@dataclass(frozen=True)
class FxRate:
    """``rate`` units of the reporting currency per one ``currency``."""

    currency: str
    rate: Decimal
    source: str
    as_of: date


@dataclass(frozen=True)
class SourceFacts:
    """One source's accepted facts for one account at one effective point.

    ``balances``/``holdings`` of ``None`` mean that resource has no accepted
    snapshot (not an empty one; an empty tuple is a verified empty snapshot).
    """

    source_kind: str
    balances_as_of: date | None = None
    balances: tuple[BalanceFact, ...] | None = None
    holdings_as_of: date | None = None
    holdings: tuple[HoldingFact, ...] | None = None
    net_value_verified: bool = False

    def __post_init__(self) -> None:
        """Refuse an unknown source kind."""
        if self.source_kind not in SOURCE_FAMILY:
            raise ValueError("unknown source_kind")

    @property
    def family(self) -> str:
        """Source family used by precedence (``csv``, ``snaptrade``, ``manual``)."""
        return SOURCE_FAMILY[self.source_kind]

    @property
    def latest(self) -> date:
        """The newest as-of this generation carries."""
        days = [d for d in (self.balances_as_of, self.holdings_as_of) if d]
        return max(days) if days else date.min


@dataclass(frozen=True)
class AccountValue:  # pylint: disable=too-many-instance-attributes
    """The resolved value of one account (exact; ``total`` in reporting currency)."""

    total: Decimal | None
    by_currency: tuple[tuple[str, Decimal], ...] = ()
    method: str = ""
    source_kind: str = ""
    data_date: date | None = None
    blockers: tuple[str, ...] = ()
    excluded_sources: tuple[str, ...] = ()
    fx: tuple[FxRate, ...] = ()
    mixed_as_of: bool = False

    @property
    def publishable(self) -> bool:
        """True when nothing blocks unattended publication of this account."""
        return self.total is not None and not self.blockers


def _check_amount(amount: Amount) -> None:
    if not isinstance(amount, Amount) or not isinstance(amount.state, FieldState):
        raise ValueError("not an Amount")
    if (amount.state is FieldState.VALUE) != (amount.value is not None):
        raise ValueError("amount state mismatch")
    if amount.value is not None and (
        not isinstance(amount.value, Decimal) or not amount.value.is_finite()
    ):
        raise ValueError("amount is not an exact decimal")


def _as_of_view(facts: SourceFacts, at: date) -> SourceFacts | None:
    """Drop resources dated after ``at``; None when nothing is left."""
    keep_b = facts.balances_as_of is not None and facts.balances_as_of <= at
    keep_h = facts.holdings_as_of is not None and facts.holdings_as_of <= at
    if not (keep_b or keep_h):
        return None
    return replace(
        facts,
        balances_as_of=facts.balances_as_of if keep_b else None,
        balances=facts.balances if keep_b else None,
        holdings_as_of=facts.holdings_as_of if keep_h else None,
        holdings=facts.holdings if keep_h else None,
    )


def _latest_per_kind(facts: Iterable[SourceFacts], at: date) -> list[SourceFacts]:
    best: dict[str, SourceFacts] = {}
    for f in facts:
        view = _as_of_view(f, at)
        if view is None:
            continue
        cur = best.get(view.source_kind)
        if cur is None or view.latest > cur.latest:
            best[view.source_kind] = view
    return [best[k] for k in sorted(best)]


def _choose(
    present: list[SourceFacts], preferred: str | None
) -> tuple[SourceFacts | None, str | None]:
    """Pick one source (or a blocker code). Never two."""
    families = {f.family for f in present}
    if preferred is None:
        if len(families) == 1:
            preferred = next(iter(families))
        elif FAMILY_CSV in families:
            preferred = FAMILY_CSV  # PRD 11.3 default before cutover
        else:
            return None, PRECEDENCE_UNRESOLVED
    chosen = [f for f in present if f.family == preferred]
    if not chosen:
        return None, PREFERRED_SOURCE_MISSING
    if len(chosen) > 1:
        return None, AMBIGUOUS_SOURCE
    return chosen[0], None


def _known(currency: str) -> bool:
    return currency not in UNKNOWN_CURRENCIES


def _classify(f: SourceFacts, blockers: list[str]) -> None:
    """Blockers that hold whatever method values the account."""
    for b in f.balances or ():
        base, _sep, suffix = b.component.partition("#")
        if suffix:
            blockers.append(DUPLICATE_COMPONENT)
        if base not in KNOWN_COMPONENTS:
            blockers.append(UNCLASSIFIED_COMPONENT)
        if b.amount.state is FieldState.VALUE and not _known(b.currency):
            blockers.append(UNKNOWN_CURRENCY)
    for h in f.holdings or ():
        if h.market_value.state is FieldState.VALUE and not _known(h.currency):
            blockers.append(UNKNOWN_CURRENCY)
        if h.cash_equivalent is True and h.counted_in_cash == "unresolved":
            blockers.append(SWEEP_UNRESOLVED)


def _add(acc: dict[str, Decimal], currency: str, value: Decimal) -> None:
    acc[currency] = acc.get(currency, Decimal(0)) + value


def _net_value(f: SourceFacts) -> BalanceFact | None:
    """Return the verified, usable broker net value, if there is exactly one."""
    if not f.net_value_verified or f.balances_as_of is None:
        return None
    rows = [
        b
        for b in f.balances or ()
        if b.component == NET_VALUE and b.amount.state is FieldState.VALUE
    ]
    return rows[0] if len(rows) == 1 and _known(rows[0].currency) else None


def _holdings(
    f: SourceFacts, acc: dict[str, Decimal], blockers: list[str], with_cash: bool
) -> None:
    for h in f.holdings or ():
        if with_cash and h.counted_in_cash == "yes":
            continue  # already inside the cash balance: counted once
        if h.market_value.state is not FieldState.VALUE:
            blockers.append(HOLDING_VALUE_UNAVAILABLE)
            continue
        _add(acc, h.currency, h.market_value.value)  # type: ignore[arg-type]


def _components(f: SourceFacts, acc: dict[str, Decimal], blockers: list[str]) -> None:
    """Cash + holdings - margin loans, at one as-of; buying power never."""
    if f.holdings is None:
        blockers.append(HOLDING_VALUE_UNAVAILABLE)
    if f.balances_as_of != f.holdings_as_of and f.holdings is not None:
        blockers.append(MIXED_AS_OF)
    rows = [(b.component.partition("#")[0], b) for b in f.balances or ()]
    cash = [b for base, b in rows if base == CASH]
    if not cash:
        blockers.append(COMPONENT_UNAVAILABLE)
    negative_cash: set[str] = set()
    for b in cash:
        value = b.signed
        if value is None:
            blockers.append(COMPONENT_UNAVAILABLE)
            continue
        if value < 0:
            negative_cash.add(b.currency)
        _add(acc, b.currency, value)
    for base, b in rows:
        if base != MARGIN_LOANS or b.amount.state is FieldState.ABSENT:
            continue  # an absent margin section reports no loan
        value = b.signed
        if value is None:
            blockers.append(COMPONENT_UNAVAILABLE)
            continue
        if value != 0 and b.currency in negative_cash:
            # negative cash may already be this loan: never count it twice
            blockers.append(MARGIN_OVERLAP)
            continue
        loan = -abs(value)  # a loan only ever reduces the account
        _add(acc, b.currency, loan)
    _holdings(f, acc, blockers, with_cash=True)


def _convert(
    acc: dict[str, Decimal], fx: Mapping[str, FxRate], blockers: list[str]
) -> tuple[Decimal | None, tuple[FxRate, ...]]:
    used: list[FxRate] = []
    total = Decimal(0)
    for currency in sorted(acc):
        if currency == REPORTING_CURRENCY:
            total += acc[currency]
            continue
        rate = fx.get(currency)
        if rate is None or rate.currency != currency or not rate.rate.is_finite():
            blockers.append(FX_MISSING)
            continue
        used.append(rate)
        total += acc[currency] * rate.rate
    return (None if blockers else total), tuple(used)


def resolve(
    facts: Iterable[SourceFacts],
    at: date,
    preferred: str | None = None,
    fx: Mapping[str, FxRate] | None = None,
) -> AccountValue:
    """Resolve one account's value at ``at`` from exactly one source."""
    if preferred is not None and preferred not in FAMILIES:
        raise ValueError("unknown preferred source family")
    present = _latest_per_kind(facts, at)
    if not present:
        return AccountValue(None, blockers=(NO_FACTS,))
    chosen, problem = _choose(present, preferred)
    if chosen is None:
        return AccountValue(
            None,
            blockers=(str(problem),),
            excluded_sources=tuple(f.source_kind for f in present),
        )
    excluded = tuple(f.source_kind for f in present if f is not chosen)
    blockers: list[str] = []
    acc: dict[str, Decimal] = {}
    mixed = False
    with localcontext() as ctx:
        ctx.prec = _EXACT_PREC
        _classify(chosen, blockers)
        net = _net_value(chosen)
        if net is not None:
            method, day = METHOD_NET_VALUE, chosen.balances_as_of
            _add(acc, net.currency, net.signed)  # type: ignore[arg-type]
            mixed = chosen.holdings_as_of not in (None, chosen.balances_as_of)
        elif chosen.balances is None:
            method, day = METHOD_HOLDINGS, chosen.holdings_as_of
            if chosen.family == FAMILY_SNAPTRADE:
                # SnapTrade positions exclude cash: holdings alone are incomplete
                blockers.append(COMPONENT_UNAVAILABLE)
            _holdings(chosen, acc, blockers, with_cash=False)
        else:
            method, day = METHOD_COMPONENTS, chosen.balances_as_of
            _components(chosen, acc, blockers)
        total, used = _convert(acc, fx or {}, blockers)
    return AccountValue(
        total=total,
        by_currency=tuple(sorted(acc.items())),
        method=method,
        source_kind=chosen.source_kind,
        data_date=day,
        blockers=tuple(dict.fromkeys(blockers)),
        excluded_sources=excluded,
        fx=used,
        mixed_as_of=mixed,
    )
