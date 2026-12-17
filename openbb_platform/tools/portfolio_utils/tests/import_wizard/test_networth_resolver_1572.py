"""Source-aware account-value resolver (#1572, FS-031).

PRD sec 10 "Cash and account value", FR-021, FR-036, AT-11, SC-005, US-04.
Synthetic fixtures only: hand-built facts and the #1496 temp SQLite sandbox. No
MySQL, SnapTrade or network access.
"""

# ruff: noqa: D101,D102,D103,F811
# pylint: disable=redefined-outer-name,missing-function-docstring,unused-import

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from portfolio_utils.import_wizard import (
    account_value as av,
    networth,
)
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from ..snaptrade.isolation import isolated_network_and_db  # noqa: F401
from .test_networth_1496 import (  # noqa: F401  (pytest fixtures)
    AS_OF,
    BROKERAGE,
    ROTH,
    household,
    wizard,
)


@pytest.fixture(autouse=True)
def _offline(request):
    """FS-006 socket block + temp HOME + dead DB for every test here."""
    request.getfixturevalue("isolated_network_and_db")


D = Decimal
DAY = date(2026, 11, 28)
# one SnapTrade batch: balances and positions retrieved at the same instant
TS = datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)


def amt(value: str | None, state: FieldState = FieldState.VALUE) -> Amount:
    return Amount(state, None if value is None else D(value))


def bal(component: str, value: str | None, ccy: str = "USD", **kw) -> av.BalanceFact:
    state = kw.pop("state", FieldState.VALUE if value is not None else FieldState.NULL)
    return av.BalanceFact(component, ccy, amt(value, state), **kw)


def hold(  # pylint: disable=too-many-arguments
    iid: str,
    value: str | None,
    ccy: str = "USD",
    cash_eq: bool | None = False,
    counted: str = "no",
    state: FieldState = FieldState.VALUE,
) -> av.HoldingFact:
    return av.HoldingFact(iid, ccy, amt(value, state), cash_eq, counted)


def api(balances=None, holdings=None, verified=False, b_day=TS, h_day=TS):
    return av.SourceFacts(
        "snaptrade",
        balances_as_of=b_day if balances is not None else None,
        balances=None if balances is None else tuple(balances),
        holdings_as_of=h_day if holdings is not None else None,
        holdings=None if holdings is None else tuple(holdings),
        net_value_verified=verified,
    )


def csv(total: str, day: date = DAY, kind: str = "csv_legacy") -> av.SourceFacts:
    return av.SourceFacts(
        kind, holdings_as_of=day, holdings=(hold("legacy:total", total),)
    )


STOCKS = hold("VTI", "100000.00")
SWEEP_IN_CASH = hold("CORE", "2500.00", cash_eq=True, counted="yes")
SWEEP_NOT_IN_CASH = hold("CORE", "2500.00", cash_eq=True, counted="no")


# -- net value ---------------------------------------------------------------------
def test_verified_net_value_is_the_account_value_never_plus_components() -> None:
    facts = api(
        [
            bal("net_value", "102000.00"),
            bal("cash", "2500.00"),
            bal("buying_power", "250000.00"),
        ],
        [STOCKS, SWEEP_IN_CASH],
        verified=True,
    )
    out = av.resolve([facts], AS_OF)
    assert (out.total, out.method, out.blockers) == (D("102000.00"), "net_value", ())
    assert out.source_kind == "snaptrade" and out.publishable


def test_unverified_net_value_is_not_used() -> None:
    facts = api(
        [bal("net_value", "999999.00"), bal("cash", "2500.00")],
        [STOCKS, SWEEP_IN_CASH],
    )
    out = av.resolve([facts], AS_OF)
    assert (out.total, out.method) == (D("102500.00"), "components")


def test_net_value_null_falls_back_to_components_never_zero() -> None:
    facts = api(
        [bal("net_value", None), bal("cash", "0")],
        [STOCKS],
        verified=True,
    )
    out = av.resolve([facts], AS_OF)
    assert (out.total, out.method) == (D("100000.00"), "components")


def test_verified_net_value_with_unknown_currency_is_blocked() -> None:
    facts = api([bal("net_value", "5.00", "XXX"), bal("cash", "5.00")], [], True)
    out = av.resolve([facts], AS_OF)
    assert out.total is None and "unknown_currency" in out.blockers


def test_mixed_as_of_is_labelled_under_net_value() -> None:
    facts = api([bal("net_value", "1.00")], [STOCKS], True, h_day=date(2026, 11, 27))
    out = av.resolve([facts], AS_OF)
    assert out.total == D("1.00") and out.mixed_as_of and out.publishable


# -- core sweep counted exactly once (SC-005) --------------------------------------
@pytest.mark.parametrize(
    "balances,holdings",
    [
        # reported both as a position and inside cash
        ([bal("cash", "2500.00")], [STOCKS, SWEEP_IN_CASH]),
        # reported only as a position (cash excludes it)
        ([bal("cash", "0.00")], [STOCKS, SWEEP_NOT_IN_CASH]),
        # reported only as cash
        ([bal("cash", "2500.00")], [STOCKS]),
    ],
    ids=["position-and-cash", "position-only", "cash-only"],
)
def test_core_sweep_counted_once(balances, holdings) -> None:
    out = av.resolve([api(balances, holdings)], AS_OF)
    assert out.total == D("102500.00") and out.publishable


def test_unresolved_sweep_blocks_unattended_publication() -> None:
    sweep = hold("CORE", "2500.00", cash_eq=True, counted="unresolved")
    out = av.resolve([api([bal("cash", "2500.00")], [STOCKS, sweep])], AS_OF)
    assert out.total is None and out.blockers == ("sweep_unresolved",)
    assert not out.publishable


def test_unresolved_flag_on_an_ordinary_position_does_not_block() -> None:
    plain = hold("VTI", "100000.00", cash_eq=False, counted="unresolved")
    out = av.resolve([api([bal("cash", "1.00")], [plain])], AS_OF)
    assert out.total == D("100001.00")


# -- buying power, negative cash and margin (AT-11) --------------------------------
def test_buying_power_is_never_counted() -> None:
    facts = api([bal("cash", "10.00"), bal("buying_power", "50000.00")], [STOCKS])
    assert av.resolve([facts], AS_OF).total == D("100010.00")


def test_negative_cash_is_counted_once() -> None:
    out = av.resolve([api([bal("cash", "-4000.00")], [STOCKS])], AS_OF)
    assert out.total == D("96000.00")


def test_margin_loan_is_subtracted_once() -> None:
    loan = bal("margin.loan_balances", "3000.00", sign_convention="liability_positive")
    out = av.resolve([api([bal("cash", "100.00"), loan], [STOCKS])], AS_OF)
    assert out.total == D("97100.00")


def test_negative_cash_and_margin_loan_together_are_not_guessed() -> None:
    loan = bal("margin.loan_balances", "3000.00", sign_convention="liability_positive")
    out = av.resolve([api([bal("cash", "-3000.00"), loan], [STOCKS])], AS_OF)
    assert out.total is None and "margin_overlap_unresolved" in out.blockers


def test_margin_section_absent_is_no_loan_but_null_is_unknown() -> None:
    absent = bal("margin.loan_balances", None, "XXX", state=FieldState.ABSENT)
    out = av.resolve([api([bal("cash", "1.00"), absent], [STOCKS])], AS_OF)
    assert out.total == D("100001.00")
    null = bal("margin.loan_balances", None, "XXX", state=FieldState.NULL)
    out = av.resolve([api([bal("cash", "1.00"), null], [STOCKS])], AS_OF)
    assert out.total is None and "component_unavailable" in out.blockers


# -- VSTATE: zero, null, absent, unsupported stay distinct ------------------------
def test_real_zero_cash_counts_but_null_cash_never_becomes_zero() -> None:
    assert av.resolve([api([bal("cash", "0")], [STOCKS])], AS_OF).total == D(
        "100000.00"
    )
    out = av.resolve([api([bal("cash", None)], [STOCKS])], AS_OF)
    assert out.total is None and out.blockers == ("component_unavailable",)


def test_unsupported_holding_value_blocks() -> None:
    bad = hold("BOND", None, state=FieldState.UNSUPPORTED)
    out = av.resolve([api([bal("cash", "1.00")], [STOCKS, bad])], AS_OF)
    assert out.total is None and "holding_value_unavailable" in out.blockers


def test_api_positions_without_cash_are_incomplete() -> None:
    out = av.resolve([api(None, [STOCKS])], AS_OF)
    assert out.total is None and "component_unavailable" in out.blockers


def test_components_across_different_dates_are_not_summed() -> None:
    facts = api([bal("cash", "1.00")], [STOCKS], h_day=date(2026, 11, 27))
    out = av.resolve([facts], AS_OF)
    assert out.total is None and "mixed_as_of" in out.blockers


# -- currencies and FX --------------------------------------------------------------
def test_two_currencies_need_a_shown_fx_rate() -> None:
    facts = api(
        [bal("cash", "100.00"), bal("cash", "200.00", "CAD")],
        [STOCKS, hold("XIU", "1000.00", "CAD")],
    )
    out = av.resolve([facts], AS_OF)
    assert out.total is None and out.blockers == ("fx_missing",)
    assert dict(out.by_currency) == {"USD": D("100100.00"), "CAD": D("1200.00")}
    rate = av.FxRate("CAD", D("0.712345678901"), "synthetic-fx", DAY)
    out = av.resolve([facts], AS_OF, fx={"CAD": rate})
    assert out.total == D("100100.00") + D("1200.00") * D("0.712345678901")
    assert out.fx == (rate,) and out.publishable


def test_fx_conversion_is_exact_beyond_default_precision() -> None:
    big, rate = D("1234567890123456.12345678"), D("1.234567890123")
    facts = api([bal("cash", str(big), "EUR")], [])
    out = av.resolve([facts], AS_OF, fx={"EUR": av.FxRate("EUR", rate, "s", DAY)})
    # the default 28-digit context would give ...318.916328801494
    assert out.total == D("1524157875323318.91632880149397938394")


@pytest.mark.parametrize("where", ["cash", "holding"])
def test_unknown_currency_blocks_the_account(where: str) -> None:
    if where == "cash":
        facts = api([bal("cash", "5.00", "XXX")], [STOCKS])
    else:
        facts = api([bal("cash", "5.00")], [hold("ODD", "5.00", "XXX")])
    out = av.resolve([facts], AS_OF)
    assert out.total is None and "unknown_currency" in out.blockers


def test_absent_section_marker_currency_does_not_block() -> None:
    marker = bal("buying_power", None, "XXX", state=FieldState.ABSENT)
    out = av.resolve([api([bal("cash", "1.00"), marker], [STOCKS])], AS_OF)
    assert out.total == D("100001.00")


@pytest.mark.parametrize(
    "component,blocker",
    [("cash#2", "duplicate_component"), ("accrued_interest", "unclassified_component")],
)
def test_unclassified_or_duplicate_component_blocks(component, blocker) -> None:
    facts = api(
        [bal("net_value", "100.00"), bal("cash", "1.00"), bal(component, "1.00")],
        [],
        verified=True,
    )
    out = av.resolve([facts], AS_OF)
    assert out.total is None and blocker in out.blockers


# -- source precedence: one source per account -------------------------------------
BOTH = [csv("160000.00"), api([bal("net_value", "150000.00")], [], verified=True)]


def test_csv_and_api_for_one_account_never_both_count() -> None:
    out = av.resolve(BOTH, AS_OF, preferred="snaptrade")
    assert (out.total, out.source_kind) == (D("150000.00"), "snaptrade")
    assert out.excluded_sources == ("csv_legacy",)
    out = av.resolve(BOTH, AS_OF, preferred="csv")
    assert (out.total, out.source_kind) == (D("160000.00"), "csv_legacy")
    assert out.excluded_sources == ("snaptrade",)


def test_default_precedence_is_csv_before_cutover() -> None:
    out = av.resolve(BOTH, AS_OF)
    assert out.source_kind == "csv_legacy" and out.total == D("160000.00")


def test_single_api_source_needs_no_precedence() -> None:
    out = av.resolve(BOTH[1:], AS_OF)
    assert out.source_kind == "snaptrade" and out.total == D("150000.00")


def test_preferred_source_missing_is_unknown_not_the_other_source() -> None:
    out = av.resolve(BOTH[1:], AS_OF, preferred="csv")
    assert out.total is None and out.blockers == ("preferred_source_missing",)
    assert out.excluded_sources == ("snaptrade",)


def test_one_family_two_kinds_same_date_is_not_ambiguous() -> None:
    facts = [csv("1.00"), csv("2.00", kind="csv_import")]
    out = av.resolve(facts, AS_OF)
    assert (out.total, out.source_kind, out.blockers) == (D("2.00"), "csv_import", ())


def test_latest_generation_on_or_before_as_of_per_source() -> None:
    old, new = csv("1.00", date(2026, 10, 31)), csv("2.00", date(2026, 12, 15))
    out = av.resolve([old, new], AS_OF)
    assert (out.total, out.data_date) == (D("1.00"), date(2026, 10, 31))


def test_bad_inputs_are_refused() -> None:
    with pytest.raises(ValueError):
        av.SourceFacts("broker_scrape")
    with pytest.raises(ValueError):
        av.HoldingFact("X", "USD", amt("1"), True, "maybe")
    with pytest.raises(ValueError):
        av.BalanceFact("cash", "USD", amt("1"), "sideways")
    with pytest.raises(ValueError):
        av.resolve(BOTH, AS_OF, preferred="ibkr")


# -- networth integration ------------------------------------------------------------
@dataclass(frozen=True)
class Rule:
    preferred_source: str


class Precedence:
    """Duck-typed :class:`PrecedenceTable` (``lookup(account, resource, day)``)."""

    def __init__(self, family: str | None) -> None:
        self.family = family

    def lookup(self, account_id: str, resource: str, day: date):  # noqa: ARG002
        return None if self.family is None else Rule(self.family)


def sources(*facts, family=None) -> networth.AccountSources:
    return networth.AccountSources("acct-1", tuple(facts), Precedence(family))


def test_csv_only_results_unchanged(household) -> None:
    plain = networth.compute(household.target, AS_OF)
    empty = networth.compute(household.target, AS_OF, broker={})
    assert networth.kpi_cards(plain) == networth.kpi_cards(empty)
    hist = networth.history(household.target, AS_OF, months=3, broker={})
    assert [h.net_worth for h in hist] == [
        h.net_worth for h in networth.history(household.target, AS_OF, months=3)
    ]


def test_api_net_value_replaces_csv_holdings_once(household) -> None:
    plain = networth.compute(household.target, AS_OF)
    facts = api(
        [bal("net_value", "150000.00"), bal("cash", "2500.00")],
        [STOCKS, SWEEP_IN_CASH],
        verified=True,
    )
    broker = {BROKERAGE: sources(facts, family="snaptrade")}
    result = networth.compute(household.target, AS_OF, broker=broker)
    line = {x.label: x for x in result.lines}[BROKERAGE]
    assert (line.value, line.source, line.status) == (150000.0, "snaptrade", "fresh")
    assert round(result.net_worth - plain.net_worth, 2) == -10000.0
    row = [r for r in networth.coverage_rows(result.lines) if r.get("method")][0]
    assert row["excluded_sources"] == ["csv_legacy"] and row["blockers"] == []
    # CSV preferred: the API source is shown as excluded, the CSV total is unchanged
    broker = {BROKERAGE: sources(facts, family="csv")}
    result = networth.compute(household.target, AS_OF, broker=broker)
    assert result.net_worth == plain.net_worth


def test_blocked_account_makes_a_partial_household_with_coverage(household) -> None:
    sweep = hold("CORE", "2500.00", cash_eq=True, counted="unresolved")
    facts = api([bal("cash", "2500.00")], [STOCKS, sweep])
    broker = {ROTH: sources(facts, family="snaptrade")}
    result = networth.compute(household.target, AS_OF, broker=broker)
    line = {x.label: x for x in result.lines}[ROTH]
    assert line.value is None and line.status == networth.BLOCKED
    assert result.status == "partial"
    cards = networth.kpi_cards(result)
    assert "1 needs_review" in cards[0]["delta"]
    row = [r for r in cards[0]["coverage"] if r.get("method") is not None][0]
    assert row["status"] == "needs_review" and row["blockers"] == ["sweep_unresolved"]


def test_stale_broker_value_is_flagged(household) -> None:
    facts = api([bal("net_value", "1.00")], None, True, b_day=date(2026, 9, 1))
    broker = {BROKERAGE: sources(facts, family="snaptrade")}
    line = {
        x.label: x
        for x in networth.compute(household.target, AS_OF, broker=broker).lines
    }[BROKERAGE]
    assert (line.status, line.data_date) == ("stale", "2026-09-01")


def test_conflicting_resource_precedence_blocks(household) -> None:
    class Split(Precedence):
        def lookup(self, account_id, resource, day):  # noqa: ARG002
            return Rule("snaptrade" if resource == "balances" else "csv")

    facts = api([bal("net_value", "1.00")], None, True)
    broker = {BROKERAGE: networth.AccountSources("acct-1", (facts,), Split(None))}
    line = {
        x.label: x
        for x in networth.compute(household.target, AS_OF, broker=broker).lines
    }[BROKERAGE]
    assert line.value is None and line.blockers == ("source_precedence_conflict",)


def test_resolver_logs_carry_no_values(household, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="portfolio_utils.import_wizard")
    facts = api([bal("net_value", "987654.32")], None, True)
    networth.compute(
        household.target, AS_OF, broker={BROKERAGE: sources(facts, family="snaptrade")}
    )
    for secret in ("987654", "Brokerage", "****", "acct-1"):
        assert secret not in caplog.text


def test_reader_modules_never_import_the_worker_adapter() -> None:
    pkg = Path(av.__file__).resolve().parent
    for name in ("account_value.py", "networth.py"):
        tree = ast.parse((pkg / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [("." * node.level) + (node.module or "")]
            for mod in mods:
                assert not mod.startswith("portfolio_utils.snaptrade.")
                assert mod not in ("portfolio_utils.snaptrade", "..snaptrade")


def test_before_the_first_snapshot_is_unknown_not_needs_review(household) -> None:
    facts = api([bal("net_value", "1.00")], None, True)
    broker = {ROTH: sources(facts, family="snaptrade")}
    early = date(2026, 8, 31)  # before every CSV and API snapshot of the account
    line = {
        x.label: x
        for x in networth.compute(household.target, early, broker=broker).lines
    }[ROTH]
    # #1573: the before-the-first-snapshot case is named, not a generic no_facts
    assert (line.value, line.status, line.blockers) == (
        None,
        "unknown",
        ("no_historical_snapshot",),
    )


# -- review fixes (#1572 FIX FIRST) -------------------------------------------------
def test_sweep_with_unknown_cash_equivalent_flag_blocks_not_double_counts() -> None:
    # SnapTrade may report cash_equivalent=None; counted_in_cash defaults unresolved
    spaxx = av.HoldingFact("SPAXX", "USD", amt("2500.00"), None)
    out = av.resolve([api([bal("cash", "2500.00")], [STOCKS, spaxx])], AS_OF)
    assert out.total is None and "sweep_unresolved" in out.blockers
    assert not out.publishable


def test_margin_loan_reported_positive_without_sign_convention_still_reduces() -> None:
    loan = bal("margin.loan_balances", "3000.00")  # mirror rows: asset_positive
    out = av.resolve([api([bal("cash", "100.00"), loan], [STOCKS])], AS_OF)
    assert out.total == D("97100.00")


CAD = api([bal("cash", "100.00", "CAD")], [])


@pytest.mark.parametrize(
    "rate,code",
    [
        (av.FxRate("EUR", D("0.7"), "synthetic-fx", DAY), "fx_missing"),
        (av.FxRate("CAD", D("NaN"), "synthetic-fx", DAY), "fx_invalid"),
        (av.FxRate("CAD", D("Infinity"), "synthetic-fx", DAY), "fx_invalid"),
        (av.FxRate("CAD", D("-1"), "synthetic-fx", DAY), "fx_invalid"),
        (av.FxRate("CAD", D("0"), "synthetic-fx", DAY), "fx_invalid"),
        (av.FxRate("CAD", D("0.7"), "  ", DAY), "fx_invalid"),
        (av.FxRate("CAD", D("0.7"), "synthetic-fx", date(2026, 12, 1)), "fx_stale"),
        (av.FxRate("CAD", D("0.7"), "synthetic-fx", date(2026, 10, 1)), "fx_stale"),
    ],
    ids=["wrong-ccy", "nan", "inf", "negative", "zero", "no-source", "future", "old"],
)
def test_fx_rate_is_validated(rate, code) -> None:
    out = av.resolve([CAD], AS_OF, fx={"CAD": rate})
    assert out.total is None and out.blockers == (code,) and out.fx == ()


def test_fx_window_is_a_named_constant() -> None:
    edge = date.fromordinal(DAY.toordinal() - av.FX_MAX_AGE_DAYS)
    ok = av.FxRate("CAD", D("0.5"), "synthetic-fx", edge)
    assert av.resolve([CAD], AS_OF, fx={"CAD": ok}).total == D("50.000")


def test_fx_series_picks_the_rate_for_each_valuation_date() -> None:
    rates = (
        av.FxRate("CAD", D("0.5"), "synthetic-fx", date(2026, 10, 30)),
        av.FxRate("CAD", D("0.8"), "synthetic-fx", date(2026, 11, 27)),
    )
    old = api(
        [bal("cash", "100.00", "CAD")],
        [],
        b_day=datetime(2026, 10, 31, 12),
        h_day=datetime(2026, 10, 31, 12),
    )
    assert av.resolve([old], date(2026, 10, 31), fx={"CAD": rates}).total == D("50.000")
    assert av.resolve([CAD], AS_OF, fx={"CAD": rates}).total == D("80.000")


def test_history_refuses_a_rate_that_does_not_fit_the_month_end(household) -> None:
    facts = (
        api(
            [bal("net_value", "100.00", "CAD")],
            None,
            True,
            b_day=datetime(2026, 10, 31, 12),
        ),
        api([bal("net_value", "100.00", "CAD")], None, True),
    )
    broker = {BROKERAGE: sources(*facts, family="snaptrade")}
    only_nov = {"CAD": av.FxRate("CAD", D("0.8"), "synthetic-fx", DAY)}
    months = networth.history(
        household.target, AS_OF, months=2, broker=broker, fx=only_nov
    )
    lines = [{x.label: x for x in m.lines}[BROKERAGE] for m in months]
    assert lines[0].value is None and lines[0].blockers == ("fx_stale",)
    assert lines[1].value == 80.0


def test_reviewed_csv_import_wins_over_stale_legacy_rows() -> None:
    legacy = csv("1.00", date(2026, 8, 31))
    reviewed = csv("2.00", date(2026, 11, 27), kind="csv_import")
    out = av.resolve([legacy, reviewed], AS_OF)
    assert (out.total, out.source_kind) == (D("2.00"), "csv_import")
    assert out.excluded_sources == ("csv_legacy",)
    same_day = csv("3.00", date(2026, 11, 27))
    out = av.resolve([same_day, reviewed], AS_OF)  # same date: reviewed ranks first
    assert (out.total, out.source_kind) == (D("2.00"), "csv_import")


def test_reviewed_csv_import_resolves_through_networth(household) -> None:
    reviewed = csv("170000.00", date(2026, 11, 29), kind="csv_import")
    broker = {BROKERAGE: sources(reviewed, family="csv")}
    line = {
        x.label: x
        for x in networth.compute(household.target, AS_OF, broker=broker).lines
    }[BROKERAGE]
    assert (line.value, line.source, line.blockers) == (170000.0, "csv_import", ())


def test_same_kind_same_date_tie_is_ambiguous_whatever_the_order() -> None:
    a, b = csv("1.00"), csv("2.00")
    for order in ([a, b], [b, a]):
        out = av.resolve(order, AS_OF)
        assert out.total is None and out.blockers == ("ambiguous_source",)
    assert av.resolve([a, csv("1.00")], AS_OF).total == D("1.00")  # same content


def test_components_need_one_batch_not_just_one_date() -> None:
    later = datetime(2026, 11, 28, 22, 0, tzinfo=timezone.utc)
    out = av.resolve([api([bal("cash", "1.00")], [STOCKS], h_day=later)], AS_OF)
    assert out.total is None and "mixed_as_of" in out.blockers
    dated = api([bal("cash", "1.00")], [STOCKS], b_day=DAY, h_day=DAY)
    out = av.resolve([dated], AS_OF)
    assert out.total is None and "mixed_as_of" in out.blockers
    batched = av.SourceFacts(
        "csv_import",
        balances_as_of=DAY,
        balances=(bal("cash", "1.00"),),
        holdings_as_of=DAY,
        holdings=(STOCKS,),
        balances_batch="batch-1",
        holdings_batch="batch-1",
    )
    assert av.resolve([batched], AS_OF).total == D("100001.00")
