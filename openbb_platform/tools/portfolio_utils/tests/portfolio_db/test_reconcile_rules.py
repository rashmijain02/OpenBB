"""PRD 11.3 precedence table and PRD 11.4 thresholds (FS-027, #1568)."""

# ruff: noqa: D103, D401, S311

from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.reconciliation import (
    DEFAULT_PRECEDENCE_POLICY,
    Cutover,
    PrecedenceError,
    PrecedenceRule,
    account_value_threshold,
    account_value_within,
    build_precedence_table,
    cash_within_minor_unit,
    quantity_equal,
)
from portfolio_utils.portfolio_db.reconciliation.thresholds import (
    UnknownCurrencyError,
)

from .reconcile_helpers import ACCT, AFTER, CUT, D0, OTHER, amt, table

# --- precedence: the default table is data ---------------------------------


def test_default_policy_is_frozen_data_covering_prd_rows():
    rows = {
        (r.resource, r.phase): r.preferred_source for r in DEFAULT_PRECEDENCE_POLICY
    }
    assert rows == {
        ("positions", "before_cutover"): "csv",
        ("positions", "after_cutover"): "snaptrade",
        ("balances", "before_cutover"): "csv",
        ("balances", "after_cutover"): "snaptrade",
        ("activities", "before_cutover"): "csv",
        ("activities", "after_cutover"): "snaptrade",
        ("open_lots", "always"): "csv",
        ("realized_lots", "always"): "csv",
        ("stock_plans", "always"): "csv",
    }
    assert isinstance(DEFAULT_PRECEDENCE_POLICY, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        DEFAULT_PRECEDENCE_POLICY[0].preferred_source = "snaptrade"  # type: ignore[misc]


def test_no_cutover_keeps_existing_source_for_every_date():
    t = table()
    for resource in ("positions", "balances", "activities", "open_lots"):
        assert t.lookup(ACCT, resource, AFTER).preferred_source == "csv"


def test_cutover_is_per_account_and_date():
    t = table(cutover=CUT)
    assert t.lookup(ACCT, "positions", D0).preferred_source == "csv"
    assert t.lookup(ACCT, "positions", CUT).preferred_source == "snaptrade"
    assert t.lookup(ACCT, "activities", AFTER).preferred_source == "snaptrade"
    # Not a global toggle: the other account is untouched.
    assert t.lookup(OTHER, "positions", AFTER).preferred_source == "csv"
    # Lots never move on a positions/activities cutover.
    assert t.lookup(ACCT, "open_lots", AFTER).preferred_source == "csv"
    assert t.lookup(ACCT, "realized_lots", AFTER).preferred_source == "csv"


def test_unknown_account_has_no_rule():
    assert table().lookup("acct-unknown", "positions", D0) is None


def test_cutover_requires_owner_decision_and_cutover_resource():
    with pytest.raises(PrecedenceError):
        build_precedence_table([ACCT], cutovers=[Cutover(ACCT, "positions", CUT, "")])
    with pytest.raises(PrecedenceError):
        build_precedence_table(
            [ACCT], cutovers=[Cutover(ACCT, "open_lots", CUT, "dec-1")]
        )


def _override(decided_by="owner", decision_id="dec-lots", start=date(2026, 7, 1)):
    return PrecedenceRule(
        rule_id="",
        account_id=ACCT,
        resource="open_lots",
        preferred_source="snaptrade",
        fallback_rule="owner_override",
        effective_from=start,
        effective_to=None,
        decided_by=decided_by,
        decision_id=decision_id,
    )


def test_owner_override_wins_for_its_range_only():
    t = table(overrides=[_override()])
    assert t.lookup(ACCT, "open_lots", date(2026, 7, 2)).preferred_source == (
        "snaptrade"
    )
    assert t.lookup(ACCT, "open_lots", date(2026, 6, 30)).preferred_source == "csv"
    rule = t.lookup(ACCT, "open_lots", date(2026, 7, 2))
    assert rule.decided_by == "owner" and rule.decision_id == "dec-lots"


@pytest.mark.parametrize(
    "kwargs", [{"decided_by": "default"}, {"decision_id": ""}, {"decision_id": None}]
)
def test_override_must_be_an_owner_decision(kwargs):
    with pytest.raises(PrecedenceError):
        table(overrides=[_override(**kwargs)])


def test_overlapping_owner_overrides_rejected():
    with pytest.raises(PrecedenceError):
        table(overrides=[_override(), _override(decision_id="dec-2")])


def test_rule_ids_deterministic():
    a = [r.rule_id for r in table(cutover=CUT).rules]
    b = [r.rule_id for r in table(cutover=CUT).rules]
    assert a == b and len(set(a)) == len(a)


# --- thresholds (PRD 11.4) ---------------------------------------------------


def test_quantity_compares_at_supplied_precision():
    assert quantity_equal(amt("1.500"), amt("1.5"))
    assert not quantity_equal(amt("1.5"), amt("1.5001"))
    # No tolerance hides a missing fractional holding.
    assert not quantity_equal(amt("10"), amt("10.001"))
    assert not quantity_equal(amt("10"), amt(None))
    assert not quantity_equal(amt(None), amt(None))


def test_cash_compares_to_currency_minor_unit():
    assert cash_within_minor_unit(Decimal("100.00"), Decimal("100.009"), "USD")
    assert not cash_within_minor_unit(Decimal("100.00"), Decimal("100.01"), "USD")
    assert cash_within_minor_unit(Decimal("100"), Decimal("100.9"), "JPY")
    assert not cash_within_minor_unit(Decimal("100"), Decimal("101"), "JPY")
    with pytest.raises(UnknownCurrencyError):
        cash_within_minor_unit(Decimal("1"), Decimal("1"), "XXX")


def test_account_value_threshold_larger_of_unit_or_bp():
    assert account_value_threshold(Decimal("5000"), "USD") == Decimal("1")
    assert account_value_threshold(Decimal("100000"), "USD") == Decimal("10")
    assert account_value_threshold(Decimal("-20000"), "USD") == Decimal("2")
    assert account_value_threshold(Decimal("10000"), "USD") == Decimal("1")


def test_account_value_crossing_is_strict():
    v = Decimal("100000")
    assert account_value_within(v, v - Decimal("10"), "USD")
    assert not account_value_within(v, v - Decimal("10.00000001"), "USD")
    assert account_value_within(Decimal("5000"), Decimal("5001"), "USD")
    assert not account_value_within(Decimal("5000"), Decimal("5001.01"), "USD")


def test_floats_rejected():
    with pytest.raises(TypeError):
        cash_within_minor_unit(1.0, Decimal("1"), "USD")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        account_value_within(Decimal("1"), 1.0, "USD")  # type: ignore[arg-type]
