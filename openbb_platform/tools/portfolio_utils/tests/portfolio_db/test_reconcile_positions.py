"""Positions snapshot reconciliation and PRD 11.4 semantics (FS-027, #1568)."""

# ruff: noqa: D103, D401, S311

from __future__ import annotations

from datetime import timedelta

from portfolio_utils.portfolio_db.reconciliation import (
    OwnerDecision,
    reconcile_positions,
)

from .reconcile_helpers import AFTER, CUT, D0, pos, snap, table

CSV = "csv_import"
API = "snaptrade"
AUTO = {("acct-0001", "positions")}


def _d(result, ref):
    (found,) = [d for d in result.decisions if d.candidate_ref == ref]
    return found


def _pair(api_positions=None, csv_positions=None, day=D0, **api_kw):
    csv_positions = csv_positions or [
        pos(CSV, "a", "AAA", "10", "1000.00", day=day),
        pos(CSV, "b", "BBB", "2.5", "250.00", day=day),
    ]
    api_positions = api_positions or [
        pos(API, "a", "AAA", "10.000", "1000.00", day=day),
        pos(API, "b", "BBB", "2.5", "250.00", day=day),
    ]
    return snap(CSV, csv_positions, day=day), snap(
        API, api_positions, day=day, **api_kw
    )


def test_clean_overlap_csv_canonical_api_attached():
    c, a = _pair()
    res = reconcile_positions([c, a], table())
    assert _d(res, a.snapshot_id).outcome == "accepted"
    assert _d(res, c.snapshot_id).outcome == "accepted"
    assert len(res.facts) == 2
    assert all(f.source_kind == CSV for f in res.facts)
    assert all(len(f.attached_evidence_ids) == 1 for f in res.facts)


def test_fractional_quantity_difference_not_hidden():
    c, a = _pair(
        api_positions=[
            pos(API, "a", "AAA", "10.001", "1000.00"),
            pos(API, "b", "BBB", "2.5", "250.00"),
        ]
    )
    res = reconcile_positions([c, a], table())
    d = _d(res, a.snapshot_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "arithmetic_mismatch")
    assert "quantity_mismatch" in d.reasons
    assert all(f.source_kind == CSV and not f.attached_evidence_ids for f in res.facts)


def test_missing_instrument_is_semantic():
    c, a = _pair(api_positions=[pos(API, "a", "AAA", "10", "1000.00")])
    d = _d(reconcile_positions([c, a], table()), a.snapshot_id)
    assert d.discrepancy_class == "semantic_mismatch"
    assert "missing_instrument" in d.reasons


def test_semantic_mismatch_overrides_account_value_pass():
    """Account value reconciles exactly but instrument identity conflicts."""
    csv_p = [pos(CSV, "a", "AAA", "10", "1000.00", ids=(("cusip", "111111111"),))]
    api_p = [pos(API, "a", "AAA", "10", "1000.00", ids=(("cusip", "999999999"),))]
    c, a = _pair(api_p, csv_p, day=AFTER, account_value="1000.00")
    res = reconcile_positions([c, a], table(cutover=CUT), auto_approved=AUTO)
    d = _d(res, a.snapshot_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "semantic_mismatch")
    assert "instrument_mismatch" in d.reasons
    assert res.facts == ()


def test_account_value_threshold_after_cutover():
    ok_c, ok_a = _pair(day=AFTER, account_value="1251.00")
    res = reconcile_positions([ok_c, ok_a], table(cutover=CUT), auto_approved=AUTO)
    assert _d(res, ok_a.snapshot_id).outcome == "accepted"
    assert {f.source_kind for f in res.facts} == {API}
    assert all(len(f.attached_evidence_ids) == 1 for f in res.facts)

    bad_c, bad_a = _pair(day=AFTER, account_value="1251.01")
    res = reconcile_positions([bad_c, bad_a], table(cutover=CUT), auto_approved=AUTO)
    d = _d(res, bad_a.snapshot_id)
    assert (d.discrepancy_class, d.reasons) == (
        "arithmetic_mismatch",
        ("account_value_threshold",),
    )
    assert res.facts == ()


def test_unvalued_component_blocks_account_value_proof():
    c, a = _pair(
        api_positions=[
            pos(API, "a", "AAA", "10", None, day=AFTER),
            pos(API, "b", "BBB", "2.5", "250.00", day=AFTER),
        ],
        day=AFTER,
        account_value="1250.00",
    )
    d = _d(
        reconcile_positions([c, a], table(cutover=CUT), auto_approved=AUTO),
        a.snapshot_id,
    )
    assert d.discrepancy_class == "semantic_mismatch"
    assert "component_unvalued" in d.reasons


def test_different_as_of_is_freshness_not_arithmetic():
    c = snap(CSV, [pos(CSV, "a", "AAA", "10", "1000.00")])
    later = D0 + timedelta(days=1)
    a = snap(API, [pos(API, "a", "AAA", "11", "1100.00", day=later)], day=later)
    res = reconcile_positions([c, a], table())
    d = _d(res, a.snapshot_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "freshness")
    assert "quantity_mismatch" not in d.reasons
    assert [f.source_kind for f in res.facts] == [CSV]


def test_incomplete_api_snapshot_never_canonical_even_by_owner():
    a = snap(
        API,
        [pos(API, "a", "AAA", "10", "1000.00", day=AFTER)],
        day=AFTER,
        complete=False,
    )
    od = OwnerDecision("own-1", a.snapshot_id, a.content_hash, "accept")
    res = reconcile_positions(
        [a], table(cutover=CUT), auto_approved=AUTO, owner_decisions=[od]
    )
    d = _d(res, a.snapshot_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "incomplete_snapshot")
    assert "owner_cannot_accept_incomplete" in d.reasons
    assert res.facts == ()


def test_after_cutover_manual_default_needs_approval():
    a = snap(API, [pos(API, "a", "AAA", "10", "1000.00", day=AFTER)], day=AFTER)
    res = reconcile_positions([a], table(cutover=CUT))
    assert _d(res, a.snapshot_id).discrepancy_class == "approval_required"
    assert res.facts == ()


def test_owner_accept_after_cutover():
    a = snap(API, [pos(API, "a", "AAA", "10", "1000.00", day=AFTER)], day=AFTER)
    od = OwnerDecision("own-1", a.snapshot_id, a.content_hash, "accept")
    res = reconcile_positions([a], table(cutover=CUT), owner_decisions=[od])
    d = _d(res, a.snapshot_id)
    assert (d.outcome, d.decided_by) == ("accepted", "owner")
    assert len(res.facts) == 1


def test_csv_after_cutover_is_fallback_only():
    c = snap(CSV, [pos(CSV, "a", "AAA", "10", "1000.00", day=AFTER)], day=AFTER)
    res = reconcile_positions([c], table(cutover=CUT))
    assert _d(res, c.snapshot_id).discrepancy_class == "fallback_source_only"
    assert res.facts == ()
    od = OwnerDecision("own-1", c.snapshot_id, c.content_hash, "accept")
    res = reconcile_positions([c], table(cutover=CUT), owner_decisions=[od])
    assert [f.source_kind for f in res.facts] == [CSV]


def test_currency_and_cash_equivalent_ambiguity_are_semantic():
    c, a = _pair(
        api_positions=[
            pos(API, "a", "AAA", "10", "1000.00", ccy="CAD"),
            pos(API, "b", "BBB", "2.5", "250.00", ikind="cash"),
        ]
    )
    d = _d(reconcile_positions([c, a], table()), a.snapshot_id)
    assert d.discrepancy_class == "semantic_mismatch"
    assert {"currency_mismatch", "cash_equivalent_ambiguous"} <= set(d.reasons)


def test_duplicate_csv_rows_for_one_instrument_are_ambiguous():
    c, a = _pair(
        csv_positions=[
            pos(CSV, "a1", "AAA", "4", "400.00"),
            pos(CSV, "a2", "AAA", "6", "600.00"),
            pos(CSV, "b", "BBB", "2.5", "250.00"),
        ]
    )
    d = _d(reconcile_positions([c, a], table()), a.snapshot_id)
    assert d.discrepancy_class == "ambiguous_match"


def test_api_only_in_overlap_held():
    a = snap(API, [pos(API, "a", "AAA", "10", "1000.00")])
    res = reconcile_positions([a], table())
    assert _d(res, a.snapshot_id).discrepancy_class == "source_only"
    assert res.facts == ()


def test_deterministic_and_replay_safe():
    c, a = _pair()
    once = reconcile_positions([c, a], table())
    assert reconcile_positions([a, c] * 10, table()) == once


def test_flagged_csv_snapshot_not_auto_accepted():
    c = snap(CSV, [pos(CSV, "a", "AAA", "10", "1000.00", flags=("csv_correction",))])
    res = reconcile_positions([c], table())
    d = _d(res, c.snapshot_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "source_flagged")
    assert res.facts == ()
