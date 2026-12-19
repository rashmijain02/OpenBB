"""Source-aware account value for net worth (#1572, FS-031).

One brokerage account can be described by more than one accepted source (the
legacy CSV positions, a reviewed CSV import, SnapTrade balances and positions).
:func:`resolve` picks exactly one source and values the account from it under
PRD sec 10 "Cash and account value" (FR-021, FR-036, AT-11, SC-005):

* **One source per account.** The preferred source family comes from the
  effective-dated precedence (#1568); without one, a single family needs no
  choice and CSV wins before cutover (PRD 11.3 default). An explicitly
  preferred source with no facts is unknown, never silently replaced by the
  other source. Inside a family the newest generation wins and, on the same
  date, the higher-ranked kind (a reviewed ``csv_import`` over the legacy
  ``csv_legacy`` rows). Two different generations of one kind with the same
  as-of are ambiguous, whatever order they arrive in.
* **Broker net value when verified.** A ``net_value`` in a known currency is the
  account value only when its meaning, currency and date are verified
  (``net_value_verified``). It is never added to holdings or cash.
* **Components otherwise**: cash (negative allowed) + holdings - margin loans,
  all from ONE retrieval: the same batch id or the same exact timestamp. A
  shared calendar date is not enough. Buying power is never counted; a margin
  loan only ever reduces the account, whatever sign it was reported with.
* **Core sweep counted once.** A position with ``counted_in_cash='yes'`` is
  already inside cash and is skipped; ``'no'`` is counted as a holding;
  ``'unresolved'`` blocks unless the position is explicitly not a cash
  equivalent (``cash_equivalent=False``). An unknown flag (``None``) blocks.
* **Owner sweep classification (#1634).** ``resolve(..., sweep=...)`` takes the
  account's owner-approved :class:`SweepRule` rows. A holding still
  ``'unresolved'`` whose instrument has a rule in force on the holdings'
  market day takes that rule's ``'yes'``/``'no'`` (so ``sweep_unresolved``
  clears for exactly the classified holdings and a ``'yes'`` is skipped as
  already inside cash: counted once). A broker-reported ``'yes'``/``'no'`` is
  never overridden; a withdrawn (``'unresolved'``) or ambiguous rule leaves
  the holding unresolved.
* **Blockers** (unknown currency, unclassified or duplicate component, missing
  value, unresolved sweep, ambiguous margin, mixed as-of, missing or invalid FX,
  ...) give no total and block unattended publication for that account.
  Nothing missing becomes zero; zero, null, absent and unsupported stay
  distinct.
* Currencies stay separate (:attr:`AccountValue.by_currency`). A consolidated
  total converts with an :class:`FxRate` (finite, positive, with a source)
  dated on or before the as-of and at most :data:`FX_MAX_AGE_DAYS` from the
  valuation date; the rate used is returned for display. Pass a series per
  currency to value several dates (history). Arithmetic is exact
  :class:`~decimal.Decimal`.
* **Dates are the owner's market day.** A retrieval timestamp belongs to its
  calendar date in :data:`MARKET_TZ` (America/New_York), not UTC: a retrieval
  at 21:00 ET on Nov 30 is a Nov 30 fact, so the Nov 30 month-end sees it
  (#1573). A naive timestamp is UTC; a bare date is already a market day.

Pure: no I/O, no logging, no network. Reader-side code; it uses the pure
``snaptrade_normalize`` types and never the worker adapter.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timezone
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from portfolio_utils.snaptrade_normalize.types import (
    CURRENCY_NOT_REPORTED,
    Amount,
    FieldState,
)

REPORTING_CURRENCY = "USD"
#: The owner's market timezone: a timestamp's calendar day is taken here (#1573).
MARKET_TZ = ZoneInfo("America/New_York")
UNKNOWN_CURRENCIES = frozenset({CURRENCY_NOT_REPORTED})
FAMILY_CSV, FAMILY_SNAPTRADE, FAMILY_MANUAL = "csv", "snaptrade", "manual"
SOURCE_FAMILY = {
    "snaptrade": FAMILY_SNAPTRADE,
    "csv_import": FAMILY_CSV,
    "csv_legacy": FAMILY_CSV,
    "manual": FAMILY_MANUAL,
}
FAMILIES = frozenset(SOURCE_FAMILY.values())
#: Same-date tiebreak inside a family: a reviewed import outranks legacy rows.
KIND_RANK = {"csv_import": 2, "csv_legacy": 1, "snaptrade": 1, "manual": 1}
COUNTED_IN_CASH = ("yes", "no", "unresolved")
SIGN_CONVENTIONS = ("asset_positive", "liability_positive")
#: An FX rate may be at most this many calendar days from the valuation date
#: (covers weekends and market holidays; never later than the as-of).
FX_MAX_AGE_DAYS = 5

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
FX_INVALID = "fx_invalid"
FX_STALE = "fx_stale"
AMBIGUOUS_SOURCE = "ambiguous_source"
PREFERRED_SOURCE_MISSING = "preferred_source_missing"
PRECEDENCE_UNRESOLVED = "source_precedence_unresolved"
NO_FACTS = "no_facts"

_EXACT_PREC = 96  # MONEY(24,8) x FX(24,12) and sums stay exact

AsOf = date | datetime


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


#: Owner sweep classification values (#1634); ``unresolved`` withdraws a rule.
SWEEP_VALUES = COUNTED_IN_CASH


@dataclass(frozen=True)
class SweepRule:
    """One owner sweep classification of one instrument in one account (#1634).

    In force from ``effective_from`` (a market day) until a newer rule for the
    same instrument; on the same day the later ``decided_at`` wins.
    """

    instrument_id: str
    counted_in_cash: str
    effective_from: date
    decided_at: datetime | None = None

    def __post_init__(self) -> None:
        """Refuse shapes the resolver cannot interpret."""
        if self.counted_in_cash not in SWEEP_VALUES:
            raise ValueError("invalid sweep classification")
        if not isinstance(self.effective_from, date) or isinstance(
            self.effective_from, datetime
        ):
            raise ValueError("effective_from must be a date")


def sweep_rule_at(
    rules: Iterable[SweepRule], instrument_id: str, day: date
) -> str | None:
    """Return ``'yes'``/``'no'`` in force for ``instrument_id`` on ``day``.

    None when no rule is in force, the newest one withdraws the classification
    (``'unresolved'``), or two newest rules disagree (never a guess).
    """
    hits = [
        r for r in rules if r.instrument_id == instrument_id and r.effective_from <= day
    ]
    if not hits:
        return None

    def key(rule: SweepRule) -> tuple[date, datetime]:
        stamp = _stamp(rule.decided_at) if rule.decided_at else datetime.min
        return rule.effective_from, stamp

    top = max(hits, key=key)
    if any(
        key(r) == key(top) and r.counted_in_cash != top.counted_in_cash for r in hits
    ):
        return None
    return None if top.counted_in_cash == "unresolved" else top.counted_in_cash


def apply_sweep(facts: SourceFacts, rules: Sequence[SweepRule]) -> SourceFacts:
    """Resolve the ``'unresolved'`` holdings the owner classified (#1634).

    Rules are taken at the holdings' market day. Only ``'unresolved'`` holdings
    change; nothing else in ``facts`` does.
    """
    if not rules or not facts.holdings or facts.holdings_as_of is None:
        return facts
    day = _day(facts.holdings_as_of)
    out: list[HoldingFact] = []
    changed = False
    for held in facts.holdings:
        value = None
        if held.counted_in_cash == "unresolved":
            value = sweep_rule_at(rules, held.instrument_id, day)
        if value is not None:
            out.append(replace(held, counted_in_cash=value))
            changed = True
        else:
            out.append(held)
    return replace(facts, holdings=tuple(out)) if changed else facts


@dataclass(frozen=True)
class FxRate:
    """``rate`` units of the reporting currency per one ``currency``."""

    currency: str
    rate: Decimal
    source: str
    as_of: date


@dataclass(frozen=True)
class SourceFacts:  # pylint: disable=too-many-instance-attributes
    """One source's accepted facts for one account at one effective point.

    ``balances``/``holdings`` of ``None`` mean that resource has no accepted
    snapshot (not an empty one; an empty tuple is a verified empty snapshot).
    An as-of is a date or an exact retrieval timestamp; ``*_batch`` names the
    retrieval batch when the source has one.
    """

    source_kind: str
    balances_as_of: AsOf | None = None
    balances: tuple[BalanceFact, ...] | None = None
    holdings_as_of: AsOf | None = None
    holdings: tuple[HoldingFact, ...] | None = None
    net_value_verified: bool = False
    balances_batch: str | None = None
    holdings_batch: str | None = None

    def __post_init__(self) -> None:
        """Refuse an unknown source kind."""
        if self.source_kind not in SOURCE_FAMILY:
            raise ValueError("unknown source_kind")

    @property
    def family(self) -> str:
        """Source family used by precedence (``csv``, ``snaptrade``, ``manual``)."""
        return SOURCE_FAMILY[self.source_kind]

    @property
    def latest(self) -> datetime:
        """The newest as-of this generation carries (as a UTC timestamp)."""
        stamps = [_stamp(d) for d in (self.balances_as_of, self.holdings_as_of) if d]
        return max(stamps) if stamps else datetime.min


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


def _stamp(value: AsOf) -> datetime:
    """Return a comparable naive-UTC timestamp (a bare date is its midnight)."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    return datetime.combine(value, time.min)


def market_day(value: AsOf) -> date:
    """Return the market day of ``value`` (its date in :data:`MARKET_TZ`).

    A naive timestamp is UTC; a bare date is already a market day. Shared with
    the PM canonical reader so both bound an as-of the same way (#1573).
    """
    if not isinstance(value, datetime):
        return value
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return aware.astimezone(MARKET_TZ).date()


_day = market_day


def _as_of_view(facts: SourceFacts, at: date) -> SourceFacts | None:
    """Drop resources dated after ``at``; None when nothing is left."""
    b, h = facts.balances_as_of, facts.holdings_as_of
    keep_b = b is not None and _day(b) <= at
    keep_h = h is not None and _day(h) <= at
    if not (keep_b or keep_h):
        return None
    return replace(
        facts,
        balances_as_of=b if keep_b else None,
        balances=facts.balances if keep_b else None,
        balances_batch=facts.balances_batch if keep_b else None,
        holdings_as_of=h if keep_h else None,
        holdings=facts.holdings if keep_h else None,
        holdings_batch=facts.holdings_batch if keep_h else None,
    )


def _latest_per_kind(
    facts: Iterable[SourceFacts], at: date
) -> tuple[list[SourceFacts], set[str]]:
    """Newest generation per kind, and the kinds whose newest is a tie."""
    best: dict[str, SourceFacts] = {}
    tied: set[str] = set()
    for f in facts:
        view = _as_of_view(f, at)
        if view is None:
            continue
        kind, cur = view.source_kind, best.get(view.source_kind)
        if cur is None or view.latest > cur.latest:
            best[kind] = view
            tied.discard(kind)
        elif view.latest == cur.latest and view != cur:
            tied.add(kind)  # same as-of, different content: order must not decide
    return [best[k] for k in sorted(best)], tied


def families_at(facts: Iterable[SourceFacts], at: date) -> set[str]:
    """Return the source families with a resource dated on or before ``at``."""
    return {f.family for f in facts if _as_of_view(f, at) is not None}


def _choose(
    present: list[SourceFacts], preferred: str | None, tied: set[str]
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
    chosen.sort(key=lambda f: (f.latest, KIND_RANK[f.source_kind]), reverse=True)
    top = chosen[0]
    rank = (top.latest, KIND_RANK[top.source_kind])
    if top.source_kind in tied or any(
        (f.latest, KIND_RANK[f.source_kind]) == rank for f in chosen[1:]
    ):
        return None, AMBIGUOUS_SOURCE
    return top, None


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
        if h.counted_in_cash == "unresolved" and h.cash_equivalent is not False:
            # a possible sweep with no counted-once rule: never guess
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


def _one_retrieval(f: SourceFacts) -> bool:
    """Return True when balances and holdings provably come from one retrieval.

    The same batch id is trusted only on the same market day: a reference
    reused across dates (a recycled import name) is not one retrieval (#1573).
    """
    b, h = f.balances_as_of, f.holdings_as_of
    if (
        f.balances_batch
        and f.balances_batch == f.holdings_batch
        and b is not None
        and h is not None
        and _day(b) == _day(h)
    ):
        return True
    return (
        isinstance(b, datetime) and isinstance(h, datetime) and _stamp(b) == _stamp(h)
    )


def _components(f: SourceFacts, acc: dict[str, Decimal], blockers: list[str]) -> None:
    """Cash + holdings - margin loans from one retrieval; buying power never."""
    if f.holdings is None:
        blockers.append(HOLDING_VALUE_UNAVAILABLE)
    elif not _one_retrieval(f):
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
        _add(acc, b.currency, -abs(value))  # a loan only ever reduces the account
    _holdings(f, acc, blockers, with_cash=True)


FxInput = Mapping[str, "FxRate | Sequence[FxRate]"]


def _fx_problem(rate: FxRate, currency: str, day: date, at: date) -> str | None:
    if not isinstance(rate, FxRate) or rate.currency != currency:
        return FX_MISSING
    if not isinstance(rate.rate, Decimal) or not rate.rate.is_finite():
        return FX_INVALID
    if rate.rate <= 0 or not (isinstance(rate.source, str) and rate.source.strip()):
        return FX_INVALID
    if not isinstance(rate.as_of, date) or isinstance(rate.as_of, datetime):
        return FX_INVALID
    if rate.as_of > at or abs((day - rate.as_of).days) > FX_MAX_AGE_DAYS:
        return FX_STALE
    return None


def _pick_rate(
    candidates: FxRate | Sequence[FxRate] | None, currency: str, day: date, at: date
) -> tuple[FxRate | None, str]:
    """Return the valid rate closest to ``day`` (later, then source, on ties)."""
    if candidates is None:
        return None, FX_MISSING
    pool = [candidates] if isinstance(candidates, FxRate) else list(candidates)
    good: list[FxRate] = []
    worst = FX_MISSING
    for rate in pool:
        problem = _fx_problem(rate, currency, day, at)
        if problem is None:
            good.append(rate)
        elif worst == FX_MISSING:
            worst = problem
    if not good:
        return None, worst
    good.sort(key=lambda r: (abs((day - r.as_of).days), -r.as_of.toordinal(), r.source))
    return good[0], ""


def _convert(
    acc: dict[str, Decimal],
    fx: FxInput,
    day: date,
    at: date,
    blockers: list[str],
) -> tuple[Decimal | None, tuple[FxRate, ...]]:
    used: list[FxRate] = []
    total = Decimal(0)
    for currency in sorted(acc):
        if currency == REPORTING_CURRENCY:
            total += acc[currency]
            continue
        rate, problem = _pick_rate(fx.get(currency), currency, day, at)
        if rate is None:
            blockers.append(problem)
            continue
        used.append(rate)
        total += acc[currency] * rate.rate
    if blockers:
        return None, ()
    return total, tuple(used)


def resolve(
    facts: Iterable[SourceFacts],
    at: date,
    preferred: str | None = None,
    fx: FxInput | None = None,
    sweep: Sequence[SweepRule] = (),
) -> AccountValue:
    """Resolve one account's value at ``at`` from exactly one source.

    ``sweep``: the account's owner sweep classifications (#1634).
    """
    if preferred is not None and preferred not in FAMILIES:
        raise ValueError("unknown preferred source family")
    present, tied = _latest_per_kind(facts, at)
    if not present:
        return AccountValue(None, blockers=(NO_FACTS,))
    chosen, problem = _choose(present, preferred, tied)
    if chosen is None:
        return AccountValue(
            None,
            blockers=(str(problem),),
            excluded_sources=tuple(f.source_kind for f in present),
        )
    excluded = tuple(f.source_kind for f in present if f is not chosen)
    chosen = apply_sweep(chosen, sweep)
    blockers: list[str] = []
    acc: dict[str, Decimal] = {}
    mixed = False
    with localcontext() as ctx:
        ctx.prec = _EXACT_PREC
        _classify(chosen, blockers)
        net = _net_value(chosen)
        if net is not None:
            method, stamp = METHOD_NET_VALUE, chosen.balances_as_of
            _add(acc, net.currency, net.signed)  # type: ignore[arg-type]
            h = chosen.holdings_as_of
            mixed = h is not None and _stamp(h) != _stamp(stamp)  # type: ignore[arg-type]
        elif chosen.balances is None:
            method, stamp = METHOD_HOLDINGS, chosen.holdings_as_of
            if chosen.family == FAMILY_SNAPTRADE:
                # SnapTrade positions exclude cash: holdings alone are incomplete
                blockers.append(COMPONENT_UNAVAILABLE)
            _holdings(chosen, acc, blockers, with_cash=False)
        else:
            method, stamp = METHOD_COMPONENTS, chosen.balances_as_of
            _components(chosen, acc, blockers)
        day = _day(stamp) if stamp is not None else at
        total, used = _convert(acc, fx or {}, day, at, blockers)
    return AccountValue(
        total=total,
        by_currency=tuple(sorted(acc.items())),
        method=method,
        source_kind=chosen.source_kind,
        data_date=day if stamp is not None else None,
        blockers=tuple(dict.fromkeys(blockers)),
        excluded_sources=excluded,
        fx=used,
        mixed_as_of=mixed,
    )
