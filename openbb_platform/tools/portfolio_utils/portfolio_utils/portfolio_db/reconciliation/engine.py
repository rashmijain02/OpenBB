"""Deterministic reconciliation engine (FS-027, #1568).

Pure functions over immutable evidence. They never mutate, merge or drop
evidence: an API record either attaches to an existing fact after an exact
one-to-one match, becomes its own fact under the precedence rule and an
approval (auto policy or owner), or is held as an explicit ``needs_review``
decision listing the candidate evidence. Ambiguity is never auto-resolved.

Logs carry counts only.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .compare import (
    REL_DIFFERENT,
    SEMANTIC_REASONS,
    Comparison,
    compare,
    instrument_relation,
)
from .precedence import PrecedenceRule, PrecedenceTable
from .thresholds import (
    DEFAULT_THRESHOLDS,
    Thresholds,
    UnknownCurrencyError,
    account_value_within,
    tolerance_record,
)
from .types import (
    CLASS_AMBIGUOUS,
    CLASS_APPROVAL,
    CLASS_ARITHMETIC,
    CLASS_CANCELLED,
    CLASS_DATE_OFFSET,
    CLASS_FALLBACK_ONLY,
    CLASS_FLAGGED,
    CLASS_FRESHNESS,
    CLASS_INCOMPLETE,
    CLASS_NO_RULE,
    CLASS_NONE,
    CLASS_NOT_SELECTED,
    CLASS_OWNER_REJECTED,
    CLASS_SEMANTIC,
    CLASS_SOURCE_ONLY,
    DECIDED_AUTO,
    DECIDED_OWNER,
    FAMILY_CSV,
    FAMILY_SNAPTRADE,
    OUTCOME_ACCEPTED,
    OUTCOME_NEEDS_REVIEW,
    OUTCOME_REJECTED,
    RESOURCE_ACTIVITIES,
    RESOURCE_POSITIONS,
    STATUS_CANCELLED,
    STATUS_SUPERSEDED,
    CanonicalFact,
    Decision,
    Evidence,
    EvidenceConflictError,
    OwnerDecision,
    ReconciliationResult,
    SnapshotEvidence,
    source_family,
    value_of,
)

logger = logging.getLogger(__name__)

ACTION_ATTACH = "attach"
ACTION_ACCEPT = "accept"
ACTION_REJECT = "reject"


def _dedupe(items: Iterable, key_attr: str):
    """Collapse exact replays (same id + same content); refuse changed content."""
    seen: dict[str, Any] = {}
    for item in items:
        key = getattr(item, key_attr)
        prior = seen.get(key)
        if prior is None:
            seen[key] = item
        elif prior.content_hash != item.content_hash:
            raise EvidenceConflictError("evidence_id_reused_with_new_content")
    return [seen[k] for k in sorted(seen)]


def _owner_index(
    owner_decisions: Iterable[OwnerDecision],
) -> dict[str, OwnerDecision]:
    out: dict[str, OwnerDecision] = {}
    for od in sorted(owner_decisions, key=lambda o: o.decision_id):
        if od.candidate_ref in out:
            raise EvidenceConflictError("multiple_owner_decisions_for_candidate")
        out[od.candidate_ref] = od
    return out


@dataclass
class _Acc:
    """Mutable accumulator for one run (local to the engine)."""

    decisions: list[Decision] = field(default_factory=list)
    primary: dict[str, Evidence] = field(default_factory=dict)  # fact_key -> ev
    attached: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    fact_decision: dict[str, str] = field(default_factory=dict)

    def decide(self, ev_ref: str, resource: str, account: str, **kw) -> Decision:
        d = Decision.make(
            candidate_ref=ev_ref, resource=resource, account_id=account, **kw
        )
        self.decisions.append(d)
        return d

    def add_fact(self, ev: Evidence, decision: Decision) -> None:
        self.primary[ev.fact_key] = ev
        self.fact_decision[ev.fact_key] = decision.decision_id

    def result(self, superseded: Sequence[str] = ()) -> ReconciliationResult:
        facts = []
        for key in sorted(self.primary):
            ev = self.primary[key]
            facts.append(
                CanonicalFact(
                    fact_key=key,
                    resource=ev.resource,
                    account_id=ev.account_id,
                    effective_date=ev.effective_date,
                    primary_evidence_id=ev.evidence_id,
                    source_kind=ev.source_kind,
                    attached_evidence_ids=tuple(sorted(self.attached.get(key, ()))),
                    decision_id=self.fact_decision[key],
                )
            )
        decisions = sorted(
            self.decisions, key=lambda d: (d.candidate_ref, d.decision_id)
        )
        return ReconciliationResult(
            tuple(facts), tuple(decisions), tuple(sorted(superseded))
        )


def _owner_state(od: OwnerDecision | None, content_hash: str):
    """(applicable owner decision, extra reasons)."""
    if od is None:
        return None, ()
    if od.content_hash != content_hash:
        return None, ("owner_decision_stale",)
    return od, ()


def _classify(cmp_list) -> tuple[str, set[str]]:
    reasons: set[str] = set()
    for c in cmp_list:
        reasons.update(c.semantic)
        reasons.update(c.arithmetic)
        if c.date_offset:
            reasons.add("date_offset")
    if any(c.semantic for c in cmp_list):
        return CLASS_SEMANTIC, reasons
    if any(c.arithmetic for c in cmp_list):
        return CLASS_ARITHMETIC, reasons
    return CLASS_DATE_OFFSET, reasons


# ---------------------------------------------------------------------------
# Activities
# ---------------------------------------------------------------------------


def _effective_revisions(evidence: list[Evidence]) -> tuple[list[Evidence], list[str]]:
    by_key: dict[str, list[Evidence]] = defaultdict(list)
    for ev in evidence:
        by_key[ev.fact_key].append(ev)
    current: list[Evidence] = []
    superseded: list[str] = []
    for key in sorted(by_key):
        revs = sorted(by_key[key], key=lambda e: e.revision)
        live = [e for e in revs if e.status != STATUS_SUPERSEDED]
        top = (live or revs)[-1]
        current.append(top)
        superseded.extend(e.evidence_id for e in revs if e is not top)
    return current, superseded


def reconcile_activities(  # noqa: PLR0912,PLR0915  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    evidence: Iterable[Evidence],
    precedence: PrecedenceTable,
    *,
    owner_decisions: Iterable[OwnerDecision] = (),
    auto_approved: Collection[tuple[str, str]] = (),
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> ReconciliationResult:
    """Reconcile CSV and API activity evidence into one fact per event."""
    items = [
        e for e in _dedupe(evidence, "evidence_id") if e.resource == RESOURCE_ACTIVITIES
    ]
    current, superseded = _effective_revisions(items)
    owners = _owner_index(owner_decisions)
    acc = _Acc()
    csv = [e for e in current if source_family(e.source_kind) == FAMILY_CSV]
    api = [e for e in current if source_family(e.source_kind) == FAMILY_SNAPTRADE]
    csv_by_id = {e.evidence_id: e for e in csv}
    window = thresholds.activity_date_window_days

    def rule_for(ev: Evidence) -> PrecedenceRule | None:
        return precedence.lookup(ev.account_id, RESOURCE_ACTIVITIES, ev.effective_date)

    # Candidate comparisons (API x CSV, same account, within window, related).
    comparisons: dict[str, dict[str, Comparison]] = {}
    exact_rev: dict[str, list[str]] = defaultdict(list)
    for a in api:
        cands: dict[str, Comparison] = {}
        for c in csv:
            if c.account_id != a.account_id:
                continue
            if abs((c.effective_date - a.effective_date).days) > window:
                continue
            if instrument_relation(a.instrument, c.instrument) == REL_DIFFERENT:
                continue
            cands[c.evidence_id] = compare(a, c)
        comparisons[a.evidence_id] = cands
        if a.status != STATUS_CANCELLED:
            for cid, cmp_ in cands.items():
                if cmp_.exact:
                    exact_rev[cid].append(a.evidence_id)

    claimed: dict[str, str] = {}  # csv evidence id -> api evidence id (primary api)
    csv_demoted: set[str] = set()

    for a in api:
        res, acct = RESOURCE_ACTIVITIES, a.account_id
        rule = rule_for(a)
        rid = None if rule is None else rule.rule_id
        tol = tolerance_record(a.currency)
        cands = comparisons[a.evidence_id]
        refs = sorted(cands)
        od, stale = _owner_state(owners.get(a.evidence_id), a.content_hash)
        common = dict(precedence_rule_id=rid, tolerance=tol)

        if a.status == STATUS_CANCELLED:
            acc.decide(
                a.evidence_id,
                res,
                acct,
                outcome=OUTCOME_REJECTED,
                discrepancy_class=CLASS_CANCELLED,
                reasons=("cancelled_at_source",),
                evidence_refs=refs,
                decided_by=DECIDED_AUTO,
                **common,
            )
            continue
        if od is not None:
            if od.action == ACTION_REJECT:
                acc.decide(
                    a.evidence_id,
                    res,
                    acct,
                    outcome=OUTCOME_REJECTED,
                    discrepancy_class=CLASS_OWNER_REJECTED,
                    reasons=(od.reason_code,),
                    evidence_refs=refs,
                    decided_by=DECIDED_OWNER,
                    owner_decision_id=od.decision_id,
                    **common,
                )
                continue
            target = csv_by_id.get(od.target_ref or "")
            if (
                od.action == ACTION_ATTACH
                and target is not None
                and target.account_id == a.account_id
            ):
                d = acc.decide(
                    a.evidence_id,
                    res,
                    acct,
                    outcome=OUTCOME_ACCEPTED,
                    discrepancy_class=CLASS_NONE,
                    reasons=(od.reason_code,),
                    evidence_refs=refs + [od.target_ref],
                    decided_by=DECIDED_OWNER,
                    owner_decision_id=od.decision_id,
                    **common,
                )
                claimed.setdefault(target.evidence_id, d.decision_id)
                acc.attached[target.fact_key].append(a.evidence_id)
                continue
            if od.action == ACTION_ACCEPT:
                d = acc.decide(
                    a.evidence_id,
                    res,
                    acct,
                    outcome=OUTCOME_ACCEPTED,
                    discrepancy_class=CLASS_NONE,
                    reasons=(od.reason_code,),
                    evidence_refs=refs,
                    decided_by=DECIDED_OWNER,
                    owner_decision_id=od.decision_id,
                    **common,
                )
                acc.add_fact(a, d)
                continue
            stale = ("owner_decision_invalid",)

        def hold(cls_: str, reasons, refs_=refs, _a=a, _acct=acct, _common=common):
            acc.decide(
                _a.evidence_id,
                RESOURCE_ACTIVITIES,
                _acct,
                outcome=OUTCOME_NEEDS_REVIEW,
                discrepancy_class=cls_,
                reasons=tuple(reasons) + stale,
                evidence_refs=refs_,
                decided_by=DECIDED_AUTO,
                **_common,
            )

        if rule is None:
            hold(CLASS_NO_RULE, ("no_precedence_rule",))
            continue
        exact = sorted(cid for cid, c in cands.items() if c.exact)
        ambiguous = len(exact) > 1 or any(len(exact_rev[c]) > 1 for c in exact)
        if a.flags:
            hold(CLASS_FLAGGED, ("source_flagged",))
            continue
        if ambiguous:
            hold(CLASS_AMBIGUOUS, ("multiple_candidates",))
            continue
        auto = (acct, RESOURCE_ACTIVITIES) in auto_approved
        if exact:
            (cid,) = exact
            c_ev = csv_by_id[cid]
            if rule.preferred_source == FAMILY_CSV:
                acc.decide(
                    a.evidence_id,
                    res,
                    acct,
                    outcome=OUTCOME_ACCEPTED,
                    discrepancy_class=CLASS_NONE,
                    reasons=("exact_match_attached",),
                    evidence_refs=[cid],
                    decided_by=DECIDED_AUTO,
                    **common,
                )
                claimed[cid] = ""
                acc.attached[c_ev.fact_key].append(a.evidence_id)
            elif auto:
                d = acc.decide(
                    a.evidence_id,
                    res,
                    acct,
                    outcome=OUTCOME_ACCEPTED,
                    discrepancy_class=CLASS_NONE,
                    reasons=("exact_match_api_primary",),
                    evidence_refs=[cid],
                    decided_by=DECIDED_AUTO,
                    **common,
                )
                acc.add_fact(a, d)
                acc.attached[a.fact_key].append(cid)
                claimed[cid] = a.evidence_id
                csv_demoted.add(cid)
            else:
                hold(CLASS_APPROVAL, ("approval_required",), [cid])
                claimed[cid] = ""
            continue
        if cands:
            cls_, found = _classify(list(cands.values()))
            hold(cls_, sorted(found))
            continue
        if rule.preferred_source == FAMILY_SNAPTRADE:
            if auto:
                d = acc.decide(
                    a.evidence_id,
                    res,
                    acct,
                    outcome=OUTCOME_ACCEPTED,
                    discrepancy_class=CLASS_NONE,
                    reasons=("api_authoritative",),
                    evidence_refs=(),
                    decided_by=DECIDED_AUTO,
                    **common,
                )
                acc.add_fact(a, d)
            else:
                hold(CLASS_APPROVAL, ("approval_required",))
            continue
        hold(CLASS_SOURCE_ONLY, ("not_in_authoritative_source",))

    for c in csv:
        rule = rule_for(c)
        rid = None if rule is None else rule.rule_id
        common = dict(precedence_rule_id=rid, tolerance=tolerance_record(c.currency))
        if c.evidence_id in csv_demoted:
            acc.decide(
                c.evidence_id,
                RESOURCE_ACTIVITIES,
                c.account_id,
                outcome=OUTCOME_ACCEPTED,
                discrepancy_class=CLASS_NONE,
                reasons=("attached_to_api_fact",),
                evidence_refs=[claimed[c.evidence_id]],
                decided_by=DECIDED_AUTO,
                **common,
            )
            continue
        od, stale = _owner_state(owners.get(c.evidence_id), c.content_hash)
        refs = sorted(exact_rev.get(c.evidence_id, ()))
        if od is not None and od.action in (ACTION_ACCEPT, ACTION_REJECT):
            if od.action == ACTION_REJECT:
                acc.decide(
                    c.evidence_id,
                    RESOURCE_ACTIVITIES,
                    c.account_id,
                    outcome=OUTCOME_REJECTED,
                    discrepancy_class=CLASS_OWNER_REJECTED,
                    reasons=(od.reason_code,),
                    evidence_refs=refs,
                    decided_by=DECIDED_OWNER,
                    owner_decision_id=od.decision_id,
                    **common,
                )
                continue
            d = acc.decide(
                c.evidence_id,
                RESOURCE_ACTIVITIES,
                c.account_id,
                outcome=OUTCOME_ACCEPTED,
                discrepancy_class=CLASS_NONE,
                reasons=(od.reason_code,),
                evidence_refs=refs,
                decided_by=DECIDED_OWNER,
                owner_decision_id=od.decision_id,
                **common,
            )
            acc.add_fact(c, d)
            continue
        if rule is None:
            cls_, outcome, reasons = (
                CLASS_NO_RULE,
                OUTCOME_NEEDS_REVIEW,
                ("no_precedence_rule",),
            )
        elif not c.approved:
            cls_, outcome, reasons = (
                CLASS_APPROVAL,
                OUTCOME_NEEDS_REVIEW,
                ("approval_required",),
            )
        elif c.flags:
            cls_, outcome, reasons = (
                CLASS_FLAGGED,
                OUTCOME_NEEDS_REVIEW,
                ("source_flagged",),
            )
        elif rule.preferred_source == FAMILY_CSV or c.evidence_id in claimed:
            cls_, outcome, reasons = (
                CLASS_NONE,
                OUTCOME_ACCEPTED,
                ("existing_source_authoritative",),
            )
        else:
            cls_, outcome, reasons = (
                CLASS_FALLBACK_ONLY,
                OUTCOME_NEEDS_REVIEW,
                ("fallback_requires_review",),
            )
        d = acc.decide(
            c.evidence_id,
            RESOURCE_ACTIVITIES,
            c.account_id,
            outcome=outcome,
            discrepancy_class=cls_,
            reasons=reasons + stale,
            evidence_refs=refs,
            decided_by=DECIDED_AUTO,
            **common,
        )
        if outcome == OUTCOME_ACCEPTED:
            acc.add_fact(c, d)

    result = acc.result(superseded)
    logger.info("reconcile activities: %s", sorted(result.counts().items()))
    return result


# ---------------------------------------------------------------------------
# Positions snapshots
# ---------------------------------------------------------------------------


def _snapshot_self_checks(
    s: SnapshotEvidence,
) -> tuple[list[str], list[str], list[str]]:
    """(incomplete, semantic, arithmetic) reasons on one API snapshot."""
    incomplete: list[str] = [] if s.complete else ["snapshot_incomplete"]
    sem: list[str] = []
    ari: list[str] = []
    for p in s.positions:
        if p.flags:
            sem.append("source_flagged")
        is_cash = p.instrument is not None and p.instrument.kind == "cash"
        if is_cash and p.cash_equivalent is None:
            sem.append("cash_equivalent_ambiguous")
    broker = value_of(s.account_value)
    if broker is not None:
        parts = [value_of(p.cash) for p in s.positions]
        if any(v is None for v in parts):
            sem.append("component_unvalued")
        elif any(p.currency != s.currency for p in s.positions):
            sem.append("currency_mismatch")
        else:
            total = sum(parts, start=type(broker)(0))  # type: ignore[arg-type]
            try:
                if not account_value_within(broker, total, s.currency):
                    ari.append("account_value_threshold")
            except UnknownCurrencyError:
                sem.append("currency_mismatch")
    return incomplete, sem, ari


def _pair_positions(api: SnapshotEvidence, csv: SnapshotEvidence):
    """Compare positions; return (ambiguous, semantic, arithmetic, links)."""
    sem: set[str] = set()
    ari: set[str] = set()
    ambiguous = False
    links: dict[str, str] = {}  # api evidence id -> csv evidence id
    matched_csv: dict[str, int] = defaultdict(int)
    for p in api.positions:
        rel = [
            c
            for c in csv.positions
            if instrument_relation(p.instrument, c.instrument) != REL_DIFFERENT
        ]
        if not rel:
            sem.add("missing_instrument")
            continue
        if len(rel) > 1:
            ambiguous = True
            continue
        (c,) = rel
        matched_csv[c.evidence_id] += 1
        cmp_ = compare(p, c, compare_cash=False)
        sem.update(cmp_.semantic)
        ari.update(cmp_.arithmetic)
        if cmp_.exact:
            links[p.evidence_id] = c.evidence_id
    if any(n > 1 for n in matched_csv.values()):
        ambiguous = True
    if any(c.evidence_id not in matched_csv for c in csv.positions):
        sem.add("missing_instrument")
    return ambiguous, sem, ari, links


def reconcile_positions(  # noqa: PLR0912,PLR0915  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    snapshots: Iterable[SnapshotEvidence],
    precedence: PrecedenceTable,
    *,
    owner_decisions: Iterable[OwnerDecision] = (),
    auto_approved: Collection[tuple[str, str]] = (),
) -> ReconciliationResult:
    """Choose at most one canonical positions snapshot per account and as-of."""
    snaps = _dedupe(snapshots, "snapshot_id")
    owners = _owner_index(owner_decisions)
    acc = _Acc()
    groups: dict[tuple[str, object], list[SnapshotEvidence]] = defaultdict(list)
    dates_by_family: dict[tuple[str, str], set] = defaultdict(set)
    for s in snaps:
        groups[(s.account_id, s.as_of)].append(s)
        dates_by_family[(s.account_id, source_family(s.source_kind))].add(s.as_of)

    for (account, as_of), group in sorted(
        groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))
    ):
        rule = precedence.lookup(account, RESOURCE_POSITIONS, as_of)  # type: ignore[arg-type]
        rid = None if rule is None else rule.rule_id
        by_fam: dict[str, list[SnapshotEvidence]] = defaultdict(list)
        for s in group:
            by_fam[source_family(s.source_kind)].append(s)
        csvs, apis = by_fam.get(FAMILY_CSV, []), by_fam.get(FAMILY_SNAPTRADE, [])

        def decide(
            s, outcome, cls_, reasons, refs=(), by=DECIDED_AUTO, od=None, _rid=rid
        ):
            return acc.decide(
                s.snapshot_id,
                RESOURCE_POSITIONS,
                s.account_id,
                outcome=outcome,
                discrepancy_class=cls_,
                reasons=tuple(reasons),
                evidence_refs=refs,
                decided_by=by,
                owner_decision_id=None if od is None else od.decision_id,
                precedence_rule_id=_rid,
                tolerance=tolerance_record(s.currency),
            )

        if rule is None:
            for s in group:
                decide(s, OUTCOME_NEEDS_REVIEW, CLASS_NO_RULE, ["no_precedence_rule"])
            continue
        if len(csvs) > 1 or len(apis) > 1:
            refs = [s.snapshot_id for s in group]
            for s in group:
                decide(
                    s,
                    OUTCOME_NEEDS_REVIEW,
                    CLASS_AMBIGUOUS,
                    ["multiple_snapshots"],
                    refs,
                )
            continue
        csv_s = csvs[0] if csvs else None
        api_s = apis[0] if apis else None

        # API snapshot assessment.
        api_cls = None
        api_reasons: list[str] = []
        links: dict[str, str] = {}
        if api_s is not None:
            incomplete, sem, ari = _snapshot_self_checks(api_s)
            ambiguous = False
            if csv_s is not None:
                ambiguous, psem, pari, links = _pair_positions(api_s, csv_s)
                sem += sorted(psem)
                ari += sorted(pari)
            api_reasons = sorted(set(incomplete + sem + ari))
            if incomplete:
                api_cls = CLASS_INCOMPLETE
            elif ambiguous:
                api_cls, api_reasons = CLASS_AMBIGUOUS, sorted(
                    set(api_reasons) | {"multiple_candidates"}
                )
            elif any(r in SEMANTIC_REASONS or r == "source_flagged" for r in sem):
                api_cls = CLASS_SEMANTIC
            elif ari:
                api_cls = CLASS_ARITHMETIC
            elif csv_s is None and rule.preferred_source == FAMILY_CSV:
                csv_dates = dates_by_family.get((account, FAMILY_CSV))
                api_cls = CLASS_FRESHNESS if csv_dates else CLASS_SOURCE_ONLY
                api_reasons = (
                    ["as_of_differs"] if csv_dates else ["not_in_authoritative_source"]
                )

        winner: SnapshotEvidence | None = None
        winner_decision: Decision | None = None
        # Owner choice first (an explicit correction/fallback or approval).
        owner_pick = []
        for s in (csv_s, api_s):
            if s is None:
                continue
            od, stale = _owner_state(owners.get(s.snapshot_id), s.content_hash)
            if od is not None and od.action == ACTION_ACCEPT:
                owner_pick.append((s, od))
        if len(owner_pick) == 1:
            s, od = owner_pick[0]
            if not s.complete:
                decide(
                    s,
                    OUTCOME_NEEDS_REVIEW,
                    CLASS_INCOMPLETE,
                    ["snapshot_incomplete", "owner_cannot_accept_incomplete"],
                )
                for other in (csv_s, api_s):
                    if other is not None and other is not s:
                        _default_positions_decision(
                            other,
                            rule,
                            api_cls,
                            api_reasons,
                            links,
                            decide,
                            acc,
                            auto_approved,
                            csv_s,
                            api_s,
                        )
                continue
            winner = s
            winner_decision = decide(
                s,
                OUTCOME_ACCEPTED,
                CLASS_NONE,
                [od.reason_code],
                by=DECIDED_OWNER,
                od=od,
            )
            for other in (csv_s, api_s):
                if other is not None and other is not s:
                    decide(
                        other,
                        OUTCOME_REJECTED,
                        CLASS_NOT_SELECTED,
                        ["owner_selected_other_snapshot"],
                        [s.snapshot_id],
                    )
        elif len(owner_pick) > 1:
            for s in group:
                decide(
                    s,
                    OUTCOME_NEEDS_REVIEW,
                    CLASS_AMBIGUOUS,
                    ["conflicting_owner_decisions"],
                )
            continue
        else:
            # Owner rejects.
            rejected = set()
            for s in (csv_s, api_s):
                if s is None:
                    continue
                od, _ = _owner_state(owners.get(s.snapshot_id), s.content_hash)
                if od is not None and od.action == ACTION_REJECT:
                    decide(
                        s,
                        OUTCOME_REJECTED,
                        CLASS_OWNER_REJECTED,
                        [od.reason_code],
                        by=DECIDED_OWNER,
                        od=od,
                    )
                    rejected.add(s.snapshot_id)
            csv_live = (
                csv_s
                if csv_s is not None and csv_s.snapshot_id not in rejected
                else None
            )
            api_live = (
                api_s
                if api_s is not None and api_s.snapshot_id not in rejected
                else None
            )
            winner, winner_decision = _default_positions_flow(
                rule,
                csv_live,
                api_live,
                api_cls,
                api_reasons,
                links,
                decide,
                auto_approved,
                account,
                owners,
            )
        if winner is not None and winner_decision is not None:
            other = api_s if winner is csv_s else csv_s
            reverse = {v: k for k, v in links.items()}
            for p in winner.positions:
                acc.add_fact(p, winner_decision)
                if other is not None and winner_decision.outcome == OUTCOME_ACCEPTED:
                    link = (
                        links.get(p.evidence_id)
                        if winner is api_s
                        else reverse.get(p.evidence_id)
                    )
                    if link and api_cls is None:
                        acc.attached[p.fact_key].append(link)

    result = acc.result()
    logger.info("reconcile positions: %s", sorted(result.counts().items()))
    return result


def _default_positions_decision(
    s, rule, api_cls, api_reasons, links, decide, acc, auto_approved, csv_s, api_s
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,unused-argument
    """Decision for the non-owner-chosen snapshot when the owner pick is invalid."""
    if source_family(s.source_kind) == FAMILY_SNAPTRADE and api_cls:
        decide(s, OUTCOME_NEEDS_REVIEW, api_cls, api_reasons)
    else:
        decide(s, OUTCOME_NEEDS_REVIEW, CLASS_APPROVAL, ["owner_choice_pending"])


def _default_positions_flow(  # pylint: disable=too-many-arguments,too-many-positional-arguments,unused-argument
    rule,
    csv_s,
    api_s,
    api_cls,
    api_reasons,
    links,
    decide,
    auto_approved,
    account,
    owners,
):
    """Apply the precedence rule without an owner choice."""
    winner = None
    winner_decision = None
    auto = (account, RESOURCE_POSITIONS) in auto_approved
    stale_reasons = {}
    for s in (csv_s, api_s):
        if s is not None:
            _, stale = _owner_state(owners.get(s.snapshot_id), s.content_hash)
            stale_reasons[s.snapshot_id] = list(stale)
    if rule.preferred_source == FAMILY_CSV:
        if csv_s is not None:
            if any(p.flags for p in csv_s.positions):
                decide(
                    csv_s,
                    OUTCOME_NEEDS_REVIEW,
                    CLASS_FLAGGED,
                    ["source_flagged"] + stale_reasons[csv_s.snapshot_id],
                )
            elif csv_s.approved and csv_s.complete:
                winner = csv_s
                winner_decision = decide(
                    csv_s,
                    OUTCOME_ACCEPTED,
                    CLASS_NONE,
                    ["existing_source_authoritative"]
                    + stale_reasons[csv_s.snapshot_id],
                )
            else:
                decide(
                    csv_s,
                    OUTCOME_NEEDS_REVIEW,
                    CLASS_APPROVAL,
                    ["approval_required"] + stale_reasons[csv_s.snapshot_id],
                )
        if api_s is not None:
            if api_cls is None:
                decide(
                    api_s,
                    OUTCOME_ACCEPTED,
                    CLASS_NONE,
                    ["attached_as_evidence"] + stale_reasons[api_s.snapshot_id],
                    [] if csv_s is None else [csv_s.snapshot_id],
                )
            else:
                decide(
                    api_s,
                    OUTCOME_NEEDS_REVIEW,
                    api_cls,
                    api_reasons + stale_reasons[api_s.snapshot_id],
                    [] if csv_s is None else [csv_s.snapshot_id],
                )
        return winner, winner_decision
    # SnapTrade preferred (after approved cutover).
    if api_s is not None:
        refs = [] if csv_s is None else [csv_s.snapshot_id]
        if api_cls is not None:
            decide(
                api_s,
                OUTCOME_NEEDS_REVIEW,
                api_cls,
                api_reasons + stale_reasons[api_s.snapshot_id],
                refs,
            )
        elif auto:
            winner = api_s
            winner_decision = decide(
                api_s, OUTCOME_ACCEPTED, CLASS_NONE, ["api_authoritative"], refs
            )
        else:
            decide(
                api_s,
                OUTCOME_NEEDS_REVIEW,
                CLASS_APPROVAL,
                ["approval_required"] + stale_reasons[api_s.snapshot_id],
                refs,
            )
    if csv_s is not None:
        refs = [] if api_s is None else [api_s.snapshot_id]
        if winner is not None:
            decide(csv_s, OUTCOME_ACCEPTED, CLASS_NONE, ["attached_as_evidence"], refs)
        else:
            decide(
                csv_s,
                OUTCOME_NEEDS_REVIEW,
                CLASS_FALLBACK_ONLY,
                ["fallback_requires_review"] + stale_reasons[csv_s.snapshot_id],
                refs,
            )
    return winner, winner_decision
