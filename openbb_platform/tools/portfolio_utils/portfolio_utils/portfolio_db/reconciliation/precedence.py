"""Effective-dated source precedence (PRD 11.3 default table) (FS-027, #1568).

The default table is **data** (:data:`DEFAULT_PRECEDENCE_POLICY`), expanded per
account into effective-dated :class:`PrecedenceRule` rows (data-model 3.10
``source_precedence``). A rule changes only through an owner decision: either
an approved per-account :class:`Cutover` (which selects the before/after
phase rows) or an explicit owner override rule. Precedence is per
account/resource/date, never a global "API always wins" toggle.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date

from .types import (
    DECIDED_OWNER,
    FAMILY_CSV,
    FAMILY_SNAPTRADE,
    RESOURCE_ACTIVITIES,
    RESOURCE_BALANCES,
    RESOURCE_OPEN_LOTS,
    RESOURCE_POSITIONS,
    RESOURCE_REALIZED_LOTS,
    RESOURCE_STOCK_PLANS,
    ReconciliationError,
    sha256_json,
)

PHASE_BEFORE = "before_cutover"
PHASE_AFTER = "after_cutover"
PHASE_ALWAYS = "always"
DECIDED_DEFAULT = "default"


class PrecedenceError(ReconciliationError):
    """Invalid precedence input (codes only)."""


@dataclass(frozen=True)
class PolicyRow:
    """One row of the default precedence policy."""

    resource: str
    phase: str
    preferred_source: str
    fallback_rule: str


# PRD 11.3 "Default precedence". Data, not code branches.
DEFAULT_PRECEDENCE_POLICY: tuple[PolicyRow, ...] = (
    # Positions/balances before cutover: existing approved source authoritative.
    PolicyRow(RESOURCE_POSITIONS, PHASE_BEFORE, FAMILY_CSV, "existing_authoritative"),
    PolicyRow(RESOURCE_BALANCES, PHASE_BEFORE, FAMILY_CSV, "existing_authoritative"),
    # After approved cutover: SnapTrade complete accepted generations; reviewed
    # CSV only as an explicit correction/fallback.
    PolicyRow(
        RESOURCE_POSITIONS, PHASE_AFTER, FAMILY_SNAPTRADE, "csv_reviewed_fallback"
    ),
    PolicyRow(
        RESOURCE_BALANCES, PHASE_AFTER, FAMILY_SNAPTRADE, "csv_reviewed_fallback"
    ),
    # Overlapping history: preserve existing facts; API attaches as evidence
    # only after exact or reviewed reconciliation.
    PolicyRow(
        RESOURCE_ACTIVITIES, PHASE_BEFORE, FAMILY_CSV, "api_evidence_after_match"
    ),
    # New activity after covered cutoff: SnapTrade after review/automation.
    PolicyRow(RESOURCE_ACTIVITIES, PHASE_AFTER, FAMILY_SNAPTRADE, "approval_required"),
    # Open lots: CSV until account-specific lot coverage is separately accepted.
    PolicyRow(
        RESOURCE_OPEN_LOTS, PHASE_ALWAYS, FAMILY_CSV, "until_lot_coverage_accepted"
    ),
    # Realized lots and stock plans: existing approved imports authoritative.
    PolicyRow(
        RESOURCE_REALIZED_LOTS, PHASE_ALWAYS, FAMILY_CSV, "existing_authoritative"
    ),
    PolicyRow(RESOURCE_STOCK_PLANS, PHASE_ALWAYS, FAMILY_CSV, "existing_authoritative"),
)


@dataclass(frozen=True)
class Cutover:
    """Owner-approved date from which an account's resource moves phase."""

    account_id: str
    resource: str
    cutover_date: date
    decision_id: str | None


@dataclass(frozen=True)
class PrecedenceRule:
    """Effective-dated precedence for one account/resource.

    ``effective_from`` is inclusive, ``effective_to`` exclusive; ``None``
    means unbounded.
    """

    rule_id: str
    account_id: str
    resource: str
    preferred_source: str
    fallback_rule: str
    effective_from: date | None
    effective_to: date | None
    decided_by: str
    decision_id: str | None
    policy_epoch: int = 1

    def covers(self, day: date) -> bool:
        """Return True when ``day`` falls in this rule's range."""
        if self.effective_from is not None and day < self.effective_from:
            return False
        return self.effective_to is None or day < self.effective_to


def _with_id(rule: PrecedenceRule) -> PrecedenceRule:
    payload = [
        rule.account_id,
        rule.resource,
        rule.preferred_source,
        rule.fallback_rule,
        None if rule.effective_from is None else rule.effective_from.isoformat(),
        None if rule.effective_to is None else rule.effective_to.isoformat(),
        rule.decided_by,
        rule.decision_id,
        rule.policy_epoch,
    ]
    return replace(rule, rule_id="sp:" + sha256_json(payload)[:32])


def _overlap(a: PrecedenceRule, b: PrecedenceRule) -> bool:
    a_lo = a.effective_from or date.min
    b_lo = b.effective_from or date.min
    a_hi = a.effective_to or date.max
    b_hi = b.effective_to or date.max
    return a_lo < b_hi and b_lo < a_hi


@dataclass(frozen=True)
class PrecedenceTable:
    """Expanded rules; owner overrides take priority over defaults."""

    rules: tuple[PrecedenceRule, ...]

    def lookup(
        self, account_id: str, resource: str, day: date
    ) -> PrecedenceRule | None:
        """Return the rule in force for ``account_id``/``resource`` on ``day``."""
        hits = [
            r
            for r in self.rules
            if r.account_id == account_id and r.resource == resource and r.covers(day)
        ]
        owner = [r for r in hits if r.decided_by == DECIDED_OWNER]
        pick = owner or hits
        return pick[0] if len(pick) == 1 else None


def build_precedence_table(
    accounts: Iterable[str],
    cutovers: Iterable[Cutover] = (),
    overrides: Iterable[PrecedenceRule] = (),
    policy: tuple[PolicyRow, ...] = DEFAULT_PRECEDENCE_POLICY,
    policy_epoch: int = 1,
) -> PrecedenceTable:
    """Expand the default policy per account, apply cutovers and owner overrides."""
    phased = {r.resource for r in policy if r.phase != PHASE_ALWAYS}
    cut: dict[tuple[str, str], date] = {}
    cut_decision: dict[tuple[str, str], str] = {}
    for c in cutovers:
        if not c.decision_id:
            raise PrecedenceError("cutover_requires_owner_decision")
        if c.resource not in phased:
            raise PrecedenceError("cutover_not_allowed_for_resource")
        key = (c.account_id, c.resource)
        if key in cut:
            raise PrecedenceError("duplicate_cutover")
        cut[key] = c.cutover_date
        cut_decision[key] = c.decision_id
    rules: list[PrecedenceRule] = []
    for account in sorted(set(accounts)):
        for row in policy:
            key = (account, row.resource)
            start: date | None = None
            end: date | None = None
            decided, decision = DECIDED_DEFAULT, None
            if row.phase == PHASE_BEFORE:
                end = cut.get(key)
            elif row.phase == PHASE_AFTER:
                if key not in cut:
                    continue
                start = cut[key]
                decided, decision = DECIDED_OWNER, cut_decision[key]
            rules.append(
                _with_id(
                    PrecedenceRule(
                        "",
                        account,
                        row.resource,
                        row.preferred_source,
                        row.fallback_rule,
                        start,
                        end,
                        decided,
                        decision,
                        policy_epoch,
                    )
                )
            )
    owner_rules: list[PrecedenceRule] = []
    for o in overrides:
        if o.decided_by != DECIDED_OWNER or not o.decision_id:
            raise PrecedenceError("override_requires_owner_decision")
        candidate = _with_id(o)
        for prior in owner_rules:
            if (
                prior.account_id == candidate.account_id
                and prior.resource == candidate.resource
                and _overlap(prior, candidate)
            ):
                raise PrecedenceError("overlapping_owner_overrides")
        owner_rules.append(candidate)
    # Cutover after-phase rows are owner-decided too; an override may not
    # overlap them ambiguously.
    for o in owner_rules:
        for r in rules:
            if (
                r.decided_by == DECIDED_OWNER
                and r.account_id == o.account_id
                and r.resource == o.resource
                and _overlap(r, o)
            ):
                raise PrecedenceError("override_overlaps_cutover")
    ordered = sorted(
        rules + owner_rules,
        key=lambda r: (
            r.account_id,
            r.resource,
            (r.effective_from or date.min).isoformat(),
            r.rule_id,
        ),
    )
    return PrecedenceTable(tuple(ordered))
