"""Comparable evidence, decisions and canonical facts (FS-027, #1568).

Two layers (PRD 11.3):

1. **Source evidence** (:class:`Evidence`, :class:`SnapshotEvidence`): one
   immutable record per CSV row or normalized API record. Frozen; never
   mutated, merged or deleted by reconciliation.
2. **Effective canonical fact** (:class:`CanonicalFact`): the one record per
   ``fact_key`` that analytics count, pointing at a primary evidence id plus
   any evidence attached to it after an exact or owner-reviewed match.

Every outcome is a :class:`Decision` carrying reason *codes* only. Reprs never
show amounts, quantities or symbols (``Amount`` hides its value; symbols are
``repr=False``).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from portfolio_utils.snaptrade.normalize.types import Amount, FieldState

RECONCILER_VERSION = "portfolio-db-reconcile/1"

# Source kinds (data-model 3.2 ``source_kind``) and the precedence families.
SOURCE_SNAPTRADE = "snaptrade"
SOURCE_CSV_IMPORT = "csv_import"
SOURCE_CSV_LEGACY = "csv_legacy"
SOURCE_MANUAL = "manual"
FAMILY_CSV = "csv"
FAMILY_SNAPTRADE = "snaptrade"
_FAMILY = {
    SOURCE_SNAPTRADE: FAMILY_SNAPTRADE,
    SOURCE_CSV_IMPORT: FAMILY_CSV,
    SOURCE_CSV_LEGACY: FAMILY_CSV,
    SOURCE_MANUAL: SOURCE_MANUAL,
}

RESOURCE_POSITIONS = "positions"
RESOURCE_BALANCES = "balances"
RESOURCE_ACTIVITIES = "activities"
RESOURCE_OPEN_LOTS = "open_lots"
RESOURCE_REALIZED_LOTS = "realized_lots"
RESOURCE_STOCK_PLANS = "stock_plans"

OUTCOME_ACCEPTED = "accepted"
OUTCOME_NEEDS_REVIEW = "needs_review"
OUTCOME_REJECTED = "rejected"
# data-model 3.10 ``reconciliation_decisions.outcome`` vocabulary.
_DB_OUTCOME = {
    OUTCOME_ACCEPTED: "accepted",
    OUTCOME_NEEDS_REVIEW: "deferred",
    OUTCOME_REJECTED: "rejected",
}

DECIDED_AUTO = "auto_policy"
DECIDED_OWNER = "owner"

CLASS_NONE = "none"
CLASS_AMBIGUOUS = "ambiguous_match"
CLASS_SEMANTIC = "semantic_mismatch"
CLASS_ARITHMETIC = "arithmetic_mismatch"
CLASS_FRESHNESS = "freshness"
CLASS_DATE_OFFSET = "date_offset"
CLASS_SOURCE_ONLY = "source_only"
CLASS_FALLBACK_ONLY = "fallback_source_only"
CLASS_APPROVAL = "approval_required"
CLASS_FLAGGED = "source_flagged"
CLASS_INCOMPLETE = "incomplete_snapshot"
CLASS_NO_RULE = "no_precedence_rule"
CLASS_CANCELLED = "cancelled_at_source"
CLASS_OWNER_REJECTED = "owner_rejected"
CLASS_NOT_SELECTED = "not_selected"

STATUS_EFFECTIVE = "effective"
STATUS_SUPERSEDED = "superseded"
STATUS_CANCELLED = "cancelled"


class ReconciliationError(ValueError):
    """Base error. Messages carry codes and ids only, never values."""


class EvidenceConflictError(ReconciliationError):
    """The same evidence id arrived with different content (evidence is immutable)."""


def source_family(source_kind: str) -> str:
    """Precedence family (``csv`` / ``snaptrade`` / ``manual``) of a source kind."""
    try:
        return _FAMILY[source_kind]
    except KeyError as exc:
        raise ReconciliationError("unknown_source_kind") from exc


def sha256_json(payload: Any) -> str:
    """Deterministic SHA-256 of a JSON-able payload (sorted keys)."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def canon_amount(amount: Amount) -> list[Any]:
    """Hashable canonical form of an :class:`Amount` (exact decimal text)."""
    value = None if amount.value is None else format(amount.value.normalize(), "f")
    return [amount.state.value, value]


def value_of(amount: Amount):
    """Return the decimal value when the state is VALUE, else ``None``."""
    return amount.value if amount.state is FieldState.VALUE else None


@dataclass(frozen=True)
class InstrumentRef:
    """Comparable instrument identity. ``symbol`` is hidden from repr."""

    kind: str | None
    symbol: str | None = field(default=None, repr=False)
    identifiers: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def canonical(self) -> list[Any]:
        """Hashable form."""
        sym = None if self.symbol is None else self.symbol.strip().upper()
        return [self.kind, sym, sorted(list(i) for i in self.identifiers)]


@dataclass(frozen=True)
class Evidence:
    """One immutable source record in comparable form.

    ``cash`` is the signed cash effect for activities and the reported market
    value for positions. ``approved`` marks an already-accepted existing fact
    (e.g. a published CSV import); API evidence is never pre-approved.
    """

    evidence_id: str
    fact_key: str
    source_kind: str
    resource: str
    account_id: str
    effective_date: date
    kind: str
    instrument: InstrumentRef | None
    quantity: Amount
    cash: Amount
    currency: str
    content_hash: str
    revision: int = 1
    status: str = STATUS_EFFECTIVE
    approved: bool = False
    flags: tuple[str, ...] = ()
    cash_equivalent: bool | None = None

    @classmethod
    def build(cls, **kw: Any) -> Evidence:
        """Build evidence, deriving ``content_hash`` and ``evidence_id``."""
        kw.setdefault("revision", 1)
        kw.setdefault("status", STATUS_EFFECTIVE)
        kw.setdefault("approved", False)
        kw["flags"] = tuple(sorted(set(kw.get("flags", ()))))
        kw.setdefault("cash_equivalent", None)
        source_family(kw["source_kind"])
        inst = kw.get("instrument")
        kw["content_hash"] = sha256_json(
            {
                "v": RECONCILER_VERSION,
                "fact": kw["fact_key"],
                "src": kw["source_kind"],
                "res": kw["resource"],
                "acct": kw["account_id"],
                "date": kw["effective_date"].isoformat(),
                "kind": kw["kind"],
                "inst": None if inst is None else inst.canonical(),
                "qty": canon_amount(kw["quantity"]),
                "cash": canon_amount(kw["cash"]),
                "ccy": kw["currency"],
                "rev": kw["revision"],
                "status": kw["status"],
                "approved": kw["approved"],
                "flags": list(kw["flags"]),
                "cash_eq": kw["cash_equivalent"],
            }
        )
        kw.setdefault("evidence_id", f"{kw['fact_key']}#r{kw['revision']}")
        return cls(**kw)


@dataclass(frozen=True)
class SnapshotEvidence:
    """An immutable positions snapshot from one source for one account/as-of."""

    snapshot_id: str
    source_kind: str
    account_id: str
    resource: str
    as_of: date
    complete: bool
    positions: tuple[Evidence, ...]
    account_value: Amount
    currency: str
    approved: bool
    content_hash: str

    @classmethod
    def build(cls, **kw: Any) -> SnapshotEvidence:
        """Build a snapshot, deriving ``content_hash`` and ``snapshot_id``."""
        kw.setdefault("resource", RESOURCE_POSITIONS)
        kw.setdefault("approved", False)
        kw["positions"] = tuple(
            sorted(kw.get("positions", ()), key=lambda p: p.evidence_id)
        )
        source_family(kw["source_kind"])
        kw["content_hash"] = sha256_json(
            {
                "v": RECONCILER_VERSION,
                "src": kw["source_kind"],
                "acct": kw["account_id"],
                "res": kw["resource"],
                "as_of": kw["as_of"].isoformat(),
                "complete": kw["complete"],
                "positions": [p.content_hash for p in kw["positions"]],
                "value": canon_amount(kw["account_value"]),
                "ccy": kw["currency"],
                "approved": kw["approved"],
            }
        )
        kw.setdefault(
            "snapshot_id", f"{kw['source_kind']}:snap:{kw['content_hash'][:32]}"
        )
        return cls(**kw)


@dataclass(frozen=True)
class OwnerDecision:
    """An owner's resolution of a held candidate.

    ``action``: ``attach`` (link evidence to ``target_ref``'s fact), ``accept``
    (make the candidate canonical) or ``reject``. It applies only while the
    candidate's ``content_hash`` is unchanged, so a later correction is
    re-reviewed rather than inheriting an old decision.
    """

    decision_id: str
    candidate_ref: str
    content_hash: str
    action: str
    target_ref: str | None = None
    reason_code: str = "owner_review"


@dataclass(frozen=True)
class Decision:
    """One reconciliation decision (maps to ``reconciliation_decisions``)."""

    decision_id: str
    candidate_ref: str
    resource: str
    account_id: str
    outcome: str
    discrepancy_class: str
    reasons: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    decided_by: str
    precedence_rule_id: str | None
    owner_decision_id: str | None = None
    tolerance: tuple[tuple[str, str], ...] = ()

    @property
    def db_outcome(self) -> str:
        """Outcome in the data-model vocabulary (``needs_review`` -> ``deferred``)."""
        return _DB_OUTCOME[self.outcome]

    @classmethod
    def make(cls, **kw: Any) -> Decision:
        """Build with a deterministic id over the decision content."""
        kw["reasons"] = tuple(sorted(set(kw.get("reasons", ()))))
        kw["evidence_refs"] = tuple(sorted(set(kw.get("evidence_refs", ()))))
        kw.setdefault("owner_decision_id", None)
        kw.setdefault("tolerance", ())
        payload = {k: v for k, v in sorted(kw.items())}
        kw["decision_id"] = "rd:" + sha256_json([RECONCILER_VERSION, payload])[:32]
        return cls(**kw)


@dataclass(frozen=True)
class CanonicalFact:
    """The one effective fact for ``fact_key``."""

    fact_key: str
    resource: str
    account_id: str
    effective_date: date
    primary_evidence_id: str
    source_kind: str
    attached_evidence_ids: tuple[str, ...]
    decision_id: str


@dataclass(frozen=True)
class ReconciliationResult:
    """Deterministic engine output (sorted, order-independent)."""

    facts: tuple[CanonicalFact, ...]
    decisions: tuple[Decision, ...]
    superseded_evidence_ids: tuple[str, ...] = ()

    def counts(self) -> dict[str, int]:
        """Operational counts only (safe to log)."""
        out: dict[str, int] = {"facts": len(self.facts)}
        for d in self.decisions:
            key = f"{d.outcome}:{d.discrepancy_class}"
            out[key] = out.get(key, 0) + 1
        return out
