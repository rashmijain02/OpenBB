"""Activity reconciliation: two layers, precedence, review holds (FS-027, #1568)."""

# ruff: noqa: D103, D401, S311

from __future__ import annotations

import logging
import random
from datetime import timedelta

import pytest
from portfolio_utils.portfolio_db.reconciliation import (
    EvidenceConflictError,
    OwnerDecision,
    reconcile_activities,
)

from .reconcile_helpers import AFTER, CUT, D0, act, table

CSV = "csv_import"
API = "snaptrade"


def _decision(result, ref):
    found = [d for d in result.decisions if d.candidate_ref == ref]
    assert len(found) == 1, f"expected one decision for {ref}"
    return found[0]


def _fact_for(result, evidence_id):
    return [
        f
        for f in result.facts
        if f.primary_evidence_id == evidence_id
        or evidence_id in f.attached_evidence_ids
    ]


# --- exact matches ----------------------------------------------------------


def test_exact_match_in_overlap_attaches_api_as_evidence_to_csv_fact():
    c, a = act(CSV, "fp1"), act(API, "id1")
    res = reconcile_activities([c, a], table())
    assert len(res.facts) == 1
    fact = res.facts[0]
    assert fact.primary_evidence_id == c.evidence_id
    assert fact.attached_evidence_ids == (a.evidence_id,)
    d = _decision(res, a.evidence_id)
    assert (d.outcome, d.discrepancy_class, d.decided_by) == (
        "accepted",
        "none",
        "auto_policy",
    )
    assert d.precedence_rule_id


def test_exact_match_after_cutover_needs_approval_under_manual_default():
    c, a = act(CSV, "fp1", day=AFTER), act(API, "id1", day=AFTER)
    res = reconcile_activities([c, a], table(cutover=CUT))
    d = _decision(res, a.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "approval_required")
    # Not silently promoted; no second fact either.
    assert [f.primary_evidence_id for f in res.facts] == [c.evidence_id]


def test_exact_match_after_cutover_auto_policy_api_primary():
    c, a = act(CSV, "fp1", day=AFTER), act(API, "id1", day=AFTER)
    res = reconcile_activities(
        [c, a], table(cutover=CUT), auto_approved={("acct-0001", "activities")}
    )
    assert len(res.facts) == 1
    assert res.facts[0].primary_evidence_id == a.evidence_id
    assert res.facts[0].attached_evidence_ids == (c.evidence_id,)
    assert res.facts[0].source_kind == API


def test_cash_within_minor_unit_still_exact():
    c, a = act(CSV, "fp1", cash="12.34"), act(API, "id1", cash="12.349")
    res = reconcile_activities([c, a], table())
    assert _decision(res, a.evidence_id).outcome == "accepted"


# --- ambiguity is held, never auto-resolved ----------------------------------


def test_two_identical_csv_candidates_hold_api_for_review():
    c1, c2, a = act(CSV, "fp1"), act(CSV, "fp2"), act(API, "id1")
    res = reconcile_activities([c1, c2, a], table())
    d = _decision(res, a.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "ambiguous_match")
    assert set(d.evidence_refs) >= {c1.evidence_id, c2.evidence_id}
    # Existing accepted facts preserved; API neither inserted nor attached.
    assert sorted(f.primary_evidence_id for f in res.facts) == sorted(
        [c1.evidence_id, c2.evidence_id]
    )
    assert _fact_for(res, a.evidence_id) == []


def test_two_api_records_competing_for_one_csv_both_held():
    c, a1, a2 = act(CSV, "fp1"), act(API, "id1"), act(API, "id2")
    res = reconcile_activities([c, a1, a2], table())
    for a in (a1, a2):
        assert _decision(res, a.evidence_id).discrepancy_class == "ambiguous_match"
    assert len(res.facts) == 1


def test_identical_dividends_with_distinct_ids_stay_two_events():
    a1, a2 = act(API, "id1", day=AFTER), act(API, "id2", day=AFTER)
    res = reconcile_activities(
        [a1, a2], table(cutover=CUT), auto_approved={("acct-0001", "activities")}
    )
    assert len(res.facts) == 2


# --- semantic and arithmetic discrepancies -----------------------------------


@pytest.mark.parametrize(
    "api_kwargs,reason",
    [
        ({"kind": "interest"}, "kind_mismatch"),
        ({"cash": "-12.34"}, "sign_mismatch"),
        ({"ccy": "CAD"}, "currency_mismatch"),
        ({"ids": (("cusip", "999999999"),)}, "instrument_mismatch"),
        ({"cash": None}, "value_state_mismatch"),
    ],
)
def test_semantic_mismatch_held(api_kwargs, reason):
    csv_ids = (("cusip", "111111111"),) if "ids" in api_kwargs else ()
    c = act(CSV, "fp1", ids=csv_ids)
    a = act(API, "id1", **api_kwargs)
    res = reconcile_activities([c, a], table())
    d = _decision(res, a.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "semantic_mismatch")
    assert reason in d.reasons
    assert [f.primary_evidence_id for f in res.facts] == [c.evidence_id]


def test_arithmetic_mismatch_held():
    c, a = act(CSV, "fp1", cash="12.34"), act(API, "id1", cash="12.35")
    res = reconcile_activities([c, a], table())
    d = _decision(res, a.evidence_id)
    assert (d.discrepancy_class, d.reasons) == (
        "arithmetic_mismatch",
        ("cash_mismatch",),
    )


def test_semantic_beats_arithmetic_when_both_present():
    c = act(CSV, "fp1", cash="12.34")
    a = act(API, "id1", cash="99.00", kind="interest")
    d = _decision(reconcile_activities([c, a], table()), a.evidence_id)
    assert d.discrepancy_class == "semantic_mismatch"
    assert {"kind_mismatch", "cash_mismatch"} <= set(d.reasons)


def test_date_offset_held_not_matched():
    c, a = act(CSV, "fp1"), act(API, "id1", day=D0 + timedelta(days=1))
    d = _decision(reconcile_activities([c, a], table()), a.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "date_offset")


def test_unrelated_instrument_same_day_is_not_a_candidate():
    c = act(CSV, "fp1", symbol="BBB")
    a = act(API, "id1", symbol="AAA")
    d = _decision(reconcile_activities([c, a], table()), a.evidence_id)
    assert d.discrepancy_class == "source_only"


# --- source-only and fallbacks -----------------------------------------------


def test_api_only_in_overlap_is_held_not_inserted():
    a = act(API, "id1")
    res = reconcile_activities([a], table())
    assert _decision(res, a.evidence_id).discrepancy_class == "source_only"
    assert res.facts == ()


def test_api_only_after_cutover():
    a = act(API, "id1", day=AFTER)
    manual = reconcile_activities([a], table(cutover=CUT))
    assert _decision(manual, a.evidence_id).discrepancy_class == "approval_required"
    assert manual.facts == ()
    auto = reconcile_activities(
        [a], table(cutover=CUT), auto_approved={("acct-0001", "activities")}
    )
    assert [f.primary_evidence_id for f in auto.facts] == [a.evidence_id]


def test_csv_only_after_cutover_is_fallback_held():
    c = act(CSV, "fp1", day=AFTER)
    res = reconcile_activities([c], table(cutover=CUT))
    d = _decision(res, c.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "fallback_source_only")
    assert res.facts == ()


def test_csv_only_in_overlap_stays_canonical():
    c = act(CSV, "fp1")
    res = reconcile_activities([c], table())
    assert [f.primary_evidence_id for f in res.facts] == [c.evidence_id]
    assert _decision(res, c.evidence_id).outcome == "accepted"


def test_flagged_api_record_held_even_on_exact_match():
    c, a = act(CSV, "fp1"), act(API, "id1", flags=("sign_conflict_cash",))
    d = _decision(reconcile_activities([c, a], table()), a.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("needs_review", "source_flagged")


def test_no_precedence_rule_held():
    a = act(API, "id1", account="acct-unknown")
    d = _decision(reconcile_activities([a], table()), a.evidence_id)
    assert d.discrepancy_class == "no_precedence_rule"


def test_cancelled_at_source_rejected():
    a = act(API, "id1", status="cancelled")
    res = reconcile_activities([a], table())
    d = _decision(res, a.evidence_id)
    assert (d.outcome, d.discrepancy_class) == ("rejected", "cancelled_at_source")
    assert res.facts == ()


# --- owner decisions ----------------------------------------------------------


def test_owner_attach_resolves_ambiguity():
    c1, c2, a = act(CSV, "fp1"), act(CSV, "fp2"), act(API, "id1")
    od = OwnerDecision("own-1", a.evidence_id, a.content_hash, "attach", c2.evidence_id)
    res = reconcile_activities([c1, c2, a], table(), owner_decisions=[od])
    d = _decision(res, a.evidence_id)
    assert (d.outcome, d.decided_by) == ("accepted", "owner")
    (fact,) = _fact_for(res, a.evidence_id)
    assert fact.primary_evidence_id == c2.evidence_id
    assert len(res.facts) == 2


def test_owner_decision_on_old_content_does_not_apply():
    c1, c2, a = act(CSV, "fp1"), act(CSV, "fp2"), act(API, "id1")
    od = OwnerDecision("own-1", a.evidence_id, "0" * 64, "attach", c2.evidence_id)
    d = _decision(
        reconcile_activities([c1, c2, a], table(), owner_decisions=[od]),
        a.evidence_id,
    )
    assert d.outcome == "needs_review"
    assert "owner_decision_stale" in d.reasons


def test_owner_accept_and_reject():
    a = act(API, "id1")
    acc = OwnerDecision("own-1", a.evidence_id, a.content_hash, "accept")
    res = reconcile_activities([a], table(), owner_decisions=[acc])
    assert [f.primary_evidence_id for f in res.facts] == [a.evidence_id]
    rej = OwnerDecision("own-2", a.evidence_id, a.content_hash, "reject")
    res = reconcile_activities([a], table(), owner_decisions=[rej])
    assert res.facts == () and _decision(res, a.evidence_id).outcome == "rejected"


# --- corrections, replay, determinism -----------------------------------------


def test_correction_keeps_old_evidence_and_one_effective_version():
    c = act(CSV, "fp1")
    r1 = act(API, "id1")
    r2 = act(API, "id1", cash="13.00", revision=2)
    res = reconcile_activities([c, r1, r2], table())
    assert r1.evidence_id in res.superseded_evidence_ids
    assert [
        d.candidate_ref for d in res.decisions if d.candidate_ref == r1.evidence_id
    ] == []
    assert _decision(res, r2.evidence_id).discrepancy_class == "arithmetic_mismatch"
    keys = [f.fact_key for f in res.facts]
    assert len(keys) == len(set(keys))


def test_replay_ten_times_changes_nothing():
    batch = [act(CSV, "fp1"), act(API, "id1"), act(API, "id2", cash="5.00")]
    once = reconcile_activities(batch, table())
    many = reconcile_activities(batch * 10, table())
    assert once == many
    assert len(many.facts) == 1
    assert len(many.decisions) == 3


def test_same_evidence_id_with_different_content_is_refused():
    a = act(API, "id1")
    b = act(API, "id1", cash="99.00")
    with pytest.raises(EvidenceConflictError) as err:
        reconcile_activities([a, b], table())
    assert "99" not in str(err.value)


def test_output_is_order_independent():
    batch = [
        act(CSV, "fp1"),
        act(CSV, "fp2"),
        act(API, "id1"),
        act(API, "id3", kind="interest", cash="1.00"),
        act(CSV, "fp3", kind="buy", qty="5", cash="-500.00"),
        act(API, "id4", kind="buy", qty="5", cash="-500.00"),
    ]
    expected = reconcile_activities(batch, table())
    rng = random.Random(7)
    for _ in range(5):
        shuffled = batch[:]
        rng.shuffle(shuffled)
        assert reconcile_activities(shuffled, table()) == expected


def test_no_values_in_logs_or_reprs(caplog):
    c = act(CSV, "fp1", cash="987654.32", symbol="ZZCANARY")
    a = act(API, "id1", cash="987654.39", symbol="ZZCANARY")
    with caplog.at_level(logging.DEBUG):
        res = reconcile_activities([c, a], table())
    text = caplog.text + repr(res) + repr(c) + repr(a)
    assert "987654" not in text and "ZZCANARY" not in text
    assert "reconcile" in caplog.text  # counts are logged


def test_owner_attach_to_other_account_is_not_applied():
    c = act(CSV, "fp1", account="acct-0002")
    a = act(API, "id1")
    od = OwnerDecision("own-1", a.evidence_id, a.content_hash, "attach", c.evidence_id)
    res = reconcile_activities([c, a], table(), owner_decisions=[od])
    d = _decision(res, a.evidence_id)
    assert d.outcome == "needs_review" and "owner_decision_invalid" in d.reasons
    assert _fact_for(res, a.evidence_id) == []


def test_demoted_csv_gets_its_own_decision_after_cutover():
    c, a = act(CSV, "fp1", day=AFTER), act(API, "id1", day=AFTER)
    res = reconcile_activities(
        [c, a], table(cutover=CUT), auto_approved={("acct-0001", "activities")}
    )
    d = _decision(res, c.evidence_id)
    assert (d.outcome, d.reasons) == ("accepted", ("attached_to_api_fact",))
    assert d.evidence_refs == (a.evidence_id,)
