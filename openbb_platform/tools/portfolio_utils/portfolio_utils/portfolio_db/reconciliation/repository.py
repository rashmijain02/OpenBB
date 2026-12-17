"""Narrow persistence seam for reconciliation (FS-027, #1568).

The canonical DDL is consolidated elsewhere; this module depends on no DDL.
A SQL implementation maps: evidence -> mirror/``*_source_links`` rows,
decisions -> ``reconciliation_decisions``, effective facts -> the effective
pointer (``effective_revision_id`` / ``canonical_generations``).

Contract: evidence is append-only (identical replay is a no-op, changed
content under an existing id is refused); decisions are append-only by
deterministic id; exactly one effective fact per ``fact_key``, with prior
versions kept as history.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from typing import Protocol, runtime_checkable

from .engine import reconcile_activities, reconcile_positions
from .precedence import PrecedenceTable
from .types import (
    CanonicalFact,
    Decision,
    Evidence,
    EvidenceConflictError,
    OwnerDecision,
    ReconciliationResult,
    SnapshotEvidence,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class ReconciliationRepository(Protocol):
    """Persistence operations the reconciler needs."""

    def add_evidence(self, evidence: Evidence) -> bool:
        """Store evidence; False on identical replay; raise on changed content."""

    def add_snapshot(self, snapshot: SnapshotEvidence) -> bool:
        """Store a snapshot; same replay/immutability contract."""

    def evidence(self) -> tuple[Evidence, ...]:
        """All stored evidence, sorted by id."""

    def snapshots(self) -> tuple[SnapshotEvidence, ...]:
        """All stored snapshots, sorted by id."""

    def owner_decisions(self) -> tuple[OwnerDecision, ...]:
        """Owner decisions recorded so far."""

    def record_result(self, result: ReconciliationResult) -> None:
        """Persist decisions and move effective-fact pointers atomically."""

    def decisions(self) -> tuple[Decision, ...]:
        """All decisions, sorted by id."""

    def effective_facts(self) -> tuple[CanonicalFact, ...]:
        """Return the one effective fact per key, sorted by key."""


class InMemoryReconciliationRepository:
    """Reference implementation used by tests and dry runs."""

    def __init__(self) -> None:
        self._evidence: dict[str, Evidence] = {}
        self._snapshots: dict[str, SnapshotEvidence] = {}
        self._owner: dict[str, OwnerDecision] = {}
        self._decisions: dict[str, Decision] = {}
        self._facts: dict[str, CanonicalFact] = {}
        self._history: dict[str, list[CanonicalFact]] = {}

    @staticmethod
    def _put(store: dict, key: str, item) -> bool:
        prior = store.get(key)
        if prior is None:
            store[key] = item
            return True
        if prior.content_hash != item.content_hash:
            raise EvidenceConflictError("evidence_id_reused_with_new_content")
        return False

    def add_evidence(self, evidence: Evidence) -> bool:
        """Append evidence (immutable)."""
        return self._put(self._evidence, evidence.evidence_id, evidence)

    def add_snapshot(self, snapshot: SnapshotEvidence) -> bool:
        """Append a snapshot (immutable)."""
        return self._put(self._snapshots, snapshot.snapshot_id, snapshot)

    def add_owner_decision(self, decision: OwnerDecision) -> None:
        """Record an owner decision (one per candidate)."""
        if decision.candidate_ref in self._owner:
            raise EvidenceConflictError("owner_decision_exists")
        self._owner[decision.candidate_ref] = decision

    def evidence(self) -> tuple[Evidence, ...]:
        """All evidence."""
        return tuple(self._evidence[k] for k in sorted(self._evidence))

    def snapshots(self) -> tuple[SnapshotEvidence, ...]:
        """All snapshots."""
        return tuple(self._snapshots[k] for k in sorted(self._snapshots))

    def owner_decisions(self) -> tuple[OwnerDecision, ...]:
        """All owner decisions."""
        return tuple(self._owner[k] for k in sorted(self._owner))

    def record_result(self, result: ReconciliationResult) -> None:
        """Append new decisions; move effective facts, keeping history."""
        for d in result.decisions:
            self._decisions.setdefault(d.decision_id, d)
        resources = {f.resource for f in result.facts} | {
            d.resource for d in result.decisions
        }
        live = {f.fact_key: f for f in result.facts}
        for key in sorted(set(self._facts) | set(live)):
            prior = self._facts.get(key)
            new = live.get(key)
            if prior is not None and prior.resource not in resources:
                continue
            if new == prior:
                continue
            if new is None:
                del self._facts[key]
            else:
                self._facts[key] = new
                self._history.setdefault(key, []).append(new)

    def decisions(self) -> tuple[Decision, ...]:
        """All decisions."""
        return tuple(self._decisions[k] for k in sorted(self._decisions))

    def effective_facts(self) -> tuple[CanonicalFact, ...]:
        """One effective fact per key."""
        return tuple(self._facts[k] for k in sorted(self._facts))

    def fact_history(self, fact_key: str) -> tuple[CanonicalFact, ...]:
        """Every version a key has had (oldest first)."""
        return tuple(self._history.get(fact_key, ()))


def run_reconciliation(
    repo: ReconciliationRepository,
    precedence: PrecedenceTable,
    *,
    auto_approved: Collection[tuple[str, str]] = (),
    extra_owner_decisions: Iterable[OwnerDecision] = (),
) -> ReconciliationResult:
    """Reconcile everything in ``repo`` and record the result (idempotent)."""
    owners = tuple(repo.owner_decisions()) + tuple(extra_owner_decisions)
    acts = reconcile_activities(
        repo.evidence(), precedence, owner_decisions=owners, auto_approved=auto_approved
    )
    poss = reconcile_positions(
        repo.snapshots(),
        precedence,
        owner_decisions=owners,
        auto_approved=auto_approved,
    )
    result = ReconciliationResult(
        tuple(sorted(acts.facts + poss.facts, key=lambda f: f.fact_key)),
        tuple(
            sorted(
                acts.decisions + poss.decisions,
                key=lambda d: (d.candidate_ref, d.decision_id),
            )
        ),
        acts.superseded_evidence_ids,
    )
    repo.record_result(result)
    logger.info("reconcile run recorded: %s", sorted(result.counts().items()))
    return result
