"""'API sync batches' review in Documents & Review (FS-030, #1571).

PRD 12.1 (Documents & Review), US-02, FR-027, FR-028, AT-16, AT-26, 15.3. The
owner reviews each staged SnapTrade batch (an FS-028 snapshot candidate or an
FS-029 activity candidate, already reconciled by FS-027) before it can affect
net worth, and approves, holds or rejects that exact candidate.

* **A source type of its own.** Rows say "API sync batch (provider evidence,
  not an uploaded file)". The widget has no upload picker or upload form and
  never goes through the evidence store, the preview or the upload receipts.
* **What a row shows** (masked, counts and dates only): source label, masked
  account label, scope (resource), provider data date and retrieval time
  (separate columns), coverage, row count, corrections, cancellations,
  duplicates, unmatched (FS-027 ``source_only``/``fallback_source_only``/
  ``ambiguous_match``), quarantined and held rows, the FS-027 discrepancy
  classes, the candidate hash and the review state. No quantity, value,
  symbol, description or account number.
* **Approval binds the exact candidate.** The decision route takes the
  ``candidate_sha256`` the owner reviewed. If the staged batch behind the
  handle no longer has that hash (a correction arrived, rows were added), the
  route answers 409 ``candidate_changed`` and writes nothing. The owner rows
  name the content-addressed publisher refs and the policy epoch
  (:mod:`portfolio_utils.portfolio_db.publish.owner_decisions`), so a changed
  or widened candidate, or a policy change (consent scope, mapping), leaves
  the earlier approval unusable; the list then reads "approval invalidated".
* **Owner-only writes.** ``POST .../decision`` needs the owner session cookie
  and its ``X-CSRF-Token`` (:mod:`.owner_auth`); the owner is the session's.
  Decisions are written as ``pdp_owner_reviewer``, never ``pdp_reconciler``.
  GETs only read (``SELECT``), never write, enqueue or fetch.
* **AI exclusion (D5, PRD 15.3).** The widget id carries the ``snaptrade_``
  prefix, so the manifest sets ``disableRetrievalForCopilot`` and the advisor
  agent denies it before retrieval, like ``import_preview``. Rows are stamped
  ``private_no_model``. Both paths are restricted for every MCP profile in
  ``capability_policy.json``.

Routes (behind the app's widget-token gate)::

    GET  /advisor/connectors/snaptrade/sync-batches
    POST /connectors/snaptrade/sync-batches/{batch_id}/decision

A hold is final for that exact candidate unless the owner releases it (an
unreleased owner hold always wins and a later approval is refused), so it is
labelled "hold (final for this candidate unless the owner releases it)" and the
route asks for ``confirm_final: true`` before writing it. ``release`` (#1626)
writes an owner release bound to the held refs and the same candidate hash;
the decision store refuses it without such a hold. After a release the batch
is reviewable again; a release frees only that exact hash.
:func:`_find` resolves a handle to the newest staged candidate in its slot
(latest retrieval time), whatever order the source yields batches in (#1626).
An older candidate in the same slot is superseded: deciding on it answers 409
``candidate_changed``. Two different candidates with the same newest retrieval
time are ambiguous and the route answers 409 ``ambiguous_batch`` without
writing. The list applies the same slot rule (:func:`_slot_states`): it shows a
superseded candidate as "superseded" and both ambiguous ones as "ambiguous",
with no approve action. A retrieval time without a timezone is never read as
local time: its whole slot is "not reviewable" in the list and the route
answers 409 ``naive_timestamp``.

Staged batches come from a :class:`BatchSource`. No production stager exists
yet, so the default is ``None`` and the list is empty (#1693); the decision
route still answers 503 (fail closed).
Logs carry counts, actions and error classes only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from fastapi import FastAPI, HTTPException, Request

from portfolio_utils import ai_privacy
from portfolio_utils.portfolio_db.connector_control import PROVIDERS
from portfolio_utils.portfolio_db.publish import (
    activities as _act,
    owner_decisions as od,
    snapshots as _snap,
)
from portfolio_utils.portfolio_db.reconciliation.types import (
    CLASS_AMBIGUOUS,
    CLASS_FALLBACK_ONLY,
    CLASS_SOURCE_ONLY,
    Decision,
)
from portfolio_utils.portfolio_db.wire_contract import (
    NOT_CONFIGURED_503,
    UNAVAILABLE_503,
)

from . import owner_auth
from .connector_panel import SOURCE_LABEL
from .masking import mask_label_in_place

LOG = logging.getLogger("portfolio_utils.import_wizard.sync_batches")

PROVIDER = "snaptrade"
WIDGET_ID = "snaptrade_sync_batches"
SOURCE_TYPE = "API sync batch (provider evidence, not an uploaded file)"
LIST_PATH = "/advisor/connectors/snaptrade/sync-batches"
DECISION_PATH = "/connectors/snaptrade/sync-batches/{batch_id}/decision"
LIST_ROUTE = "/advisor/connectors/{provider}/sync-batches"
DECISION_ROUTE = "/connectors/{provider}/sync-batches/{batch_id}/decision"
BATCH_PATHS = (LIST_PATH, DECISION_PATH)
BATCH_ID = re.compile(r"batch_[0-9a-f]{24}")
_SHA = re.compile(r"[0-9a-f]{64}")
BODY_LIMIT = 4096
FINAL = "final for this candidate unless the owner releases it"
HOLD_LABEL = f"hold ({FINAL})"
SUPERSEDED = "superseded: a newer candidate was retrieved for this batch"
AMBIGUOUS = "ambiguous: several different newest candidates for this batch"
NOT_REVIEWABLE = "not reviewable: a retrieval time has no timezone"
UNMATCHED_CLASSES = frozenset({CLASS_SOURCE_ONLY, CLASS_FALLBACK_ONLY, CLASS_AMBIGUOUS})
PUBLISHABLE_COMPLETENESS = frozenset({_snap.COMPLETE, _snap.COMPLETE_EMPTY})

Candidate = _snap.SnapshotCandidate | _act.ActivityCandidate


@dataclass(frozen=True)
class StagedBatch:
    """One reconciled candidate waiting for review (labels and decisions hidden).

    ``account_label`` is the canonical account's label (masked on output);
    ``decisions`` are the FS-027 engine decisions for the candidate's refs
    (only their discrepancy classes are shown); ``duplicates`` and
    ``quarantined`` are the stager's counts; ``coverage`` its coverage text.
    """

    candidate: Candidate = field(repr=False)
    account_label: str = field(default="", repr=False)
    decisions: tuple[Decision, ...] = field(default=(), repr=False)
    duplicates: int = 0
    quarantined: int = 0
    coverage: str | None = None


class BatchSource(Protocol):  # pylint: disable=too-few-public-methods
    """Where staged batches come from (the future stager)."""

    def staged_batches(self, owner_id: str) -> Iterable[StagedBatch]:
        """Return the owner's staged batches, newest first."""


class DecisionStore(Protocol):
    """Owner decisions: read state, record a decision."""

    def state(self, owner_id: str, refs: Iterable[str]) -> od.DecisionState:
        """Every decision naming ``refs`` and the current epoch."""

    def record(self, request: od.OwnerDecisionRequest) -> od.OwnerDecisionReport:
        """Write and commit the owner's decision."""


@dataclass
class ReviewSources:
    """What the review reads and writes; missing parts fail closed (503)."""

    batches: BatchSource | None = None
    decisions: DecisionStore | None = None


def default_sources() -> ReviewSources:
    """No stager yet; the decision store only when its own settings exist."""
    store: DecisionStore | None = None
    if os.environ.get(f"{od.ENV_PREFIX}USER", "").strip():
        store = od.MySqlOwnerDecisionStore()
    return ReviewSources(batches=None, decisions=store)


# -- candidate helpers ---------------------------------------------------------


def _resource(c: Candidate) -> str:
    return c.resource if isinstance(c, _snap.SnapshotCandidate) else "activities"


def batch_id(c: Candidate) -> str:
    """Opaque handle of a batch slot: owner, account, resource, source, as-of.

    The content hash is not part of it, so a changed candidate in the same slot
    keeps its handle and the reviewed hash tells the two apart.
    """
    key = json.dumps(
        [
            c.owner_id,
            c.account_id,
            _resource(c),
            c.source_kind,
            c.valid_as_of.astimezone(timezone.utc).isoformat(),
        ]
    )
    return "batch_" + hashlib.sha256(key.encode()).hexdigest()[:24]


def targets(c: Candidate) -> tuple[od.OwnerTarget, ...]:
    """Return the publisher refs an approval of ``c`` must name."""
    if isinstance(c, _snap.SnapshotCandidate):
        return (od.OwnerTarget(c.candidate_ref),)
    return tuple(
        od.OwnerTarget(
            c.revision_ref(r), cancelled=r.lifecycle == _act.LIFECYCLE_CANCELLED
        )
        for r in c.rows
    )


def _held_rows(c: Candidate) -> int:
    if isinstance(c, _snap.SnapshotCandidate):
        return 0
    return sum(
        1
        for r in c.rows
        if r.staged or r.review_flags or r.activity_class == _act.UNCLASSIFIED
    )


def blocked_reason(c: Candidate) -> str | None:
    """Why the publisher would refuse ``c`` whatever the owner decides."""
    if isinstance(c, _snap.SnapshotCandidate):
        if c.completeness not in PUBLISHABLE_COMPLETENESS:
            return "incomplete snapshot cannot replace accepted holdings"
        return None
    if not c.rows:
        return "empty activity batch"
    if _held_rows(c):
        return "rows held by normalization or reconciliation"
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# -- review state ----------------------------------------------------------------


def review_state(  # noqa: PLR0911  # pylint: disable=too-many-return-statements
    batch: StagedBatch, state: od.DecisionState | None
) -> str:
    """Return the owner-facing state of one batch (no values)."""
    c = batch.candidate
    blocked = blocked_reason(c)
    if blocked:
        return f"not publishable: {blocked}"
    if state is None:
        return "review state unavailable"
    refs = [t.ref for t in targets(c)]
    rows = {ref: state.rows.get(ref, ()) for ref in refs}
    owner = [d for ref in refs for d in rows[ref] if d.decided_by == od.DECIDED_OWNER]
    if any(d.outcome == "rejected" for d in owner):
        return "rejected by owner"
    if any(
        _snap.owner_hold_blocks(
            [
                (d.outcome, d.decided_by, d.reviewed_sha256)
                for d in rows[ref]
                if d.decided_by == od.DECIDED_OWNER
            ],
            c.candidate_sha256,
        )
        for ref in refs
    ):
        return f"held by owner ({FINAL})"
    current = sum(
        1
        for ref in refs
        if any(
            d.decided_by == od.DECIDED_OWNER
            and d.outcome == "accepted"
            and d.policy_epoch == state.epoch
            for d in rows[ref]
        )
    )
    if refs and current == len(refs):
        # bound to THIS candidate: every ref approved under its exact hash
        exact = all(
            any(
                d.decided_by == od.DECIDED_OWNER
                and d.outcome == "accepted"
                and d.policy_epoch == state.epoch
                and d.reviewed_sha256 == c.candidate_sha256
                for d in rows[ref]
            )
            for ref in refs
        )
        if exact:
            return "approved"
        return (
            "approval invalidated: candidate changed "
            "(rows approved under another candidate)"
        )
    if any(d.outcome == "accepted" and d.policy_epoch != state.epoch for d in owner):
        return "approval invalidated: policy changed since approval"
    if current:
        return (
            "approval invalidated: candidate changed "
            f"({current} of {len(refs)} rows approved)"
        )
    if state.epoch is not None and c.policy_epoch != state.epoch:
        return "stale: policy changed since staging; waiting for a new batch"
    if any(
        d.outcome != "accepted" and d.decided_by != od.DECIDED_OWNER
        for ref in refs
        for d in rows[ref]
    ):
        return "held by reconciliation: owner review needed"
    return "awaiting owner review"


def _next_action(state: str) -> str:
    if state == "awaiting owner review" or state.startswith("held by reconciliation"):
        return f"approve, {HOLD_LABEL} or reject this exact candidate"
    if state.startswith("held by owner"):
        return "release the hold for this exact candidate, or reject it"
    if state.startswith("approval invalidated"):
        return "review the changed candidate and approve it again"
    if state == "approved":
        return "waiting for publication; a hold or rejection still stops it"
    return "no action available"


def batch_row(
    batch: StagedBatch,
    state: od.DecisionState | None,
    now: datetime | None = None,
    slot_state: str | None = None,
) -> dict[str, Any]:
    """One review row: masked label, dates, counts and classes only.

    ``slot_state`` (from :func:`_slot_states`) replaces the review state of a
    superseded, ambiguous or unreviewable candidate; such a row offers no action.
    """
    del now  # rows carry provider and retrieval times, never "now"
    c = batch.candidate
    is_snap = isinstance(c, _snap.SnapshotCandidate)
    rows = c.rows
    classes = Counter(d.discrepancy_class for d in batch.decisions)
    discrepancies = "; ".join(f"{k}: {n}" for k, n in sorted(classes.items()))
    st = slot_state or review_state(batch, state)
    corrections = (
        0 if is_snap else sum(1 for r in c.rows if r.supersedes_content_sha256)
    )
    cancellations = (
        0
        if is_snap
        else sum(1 for r in c.rows if r.lifecycle == _act.LIFECYCLE_CANCELLED)
    )
    coverage = batch.coverage or (c.completeness if is_snap else "unknown")
    return {
        "batch_id": batch_id(c),
        "source": SOURCE_LABEL,
        "source_type": SOURCE_TYPE,
        "account": mask_label_in_place(batch.account_label) or "unlabelled account",
        "resource": _resource(c),
        "scope": f"{_resource(c)} for one account",
        "data_as_of": c.valid_as_of.astimezone(timezone.utc).date().isoformat(),
        "retrieved_at": _iso(c.observed_at) if _aware(c.observed_at) else "unknown",
        "coverage": coverage,
        "rows": len(rows),
        "corrections": corrections,
        "cancellations": cancellations,
        "duplicates": int(batch.duplicates),
        "unmatched": sum(n for k, n in classes.items() if k in UNMATCHED_CLASSES),
        "quarantined": int(batch.quarantined),
        "held_rows": _held_rows(c),
        "discrepancies": discrepancies or "none recorded",
        "candidate_sha256": c.candidate_sha256,
        "review_state": st,
        "next_action": _next_action(st),
    }


def _state(
    sources: ReviewSources, owner_id: str, batch: StagedBatch
) -> od.DecisionState | None:
    if sources.decisions is None:
        return None
    try:
        return sources.decisions.state(
            owner_id, [t.ref for t in targets(batch.candidate)]
        )
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        LOG.info("sync batches: decision state unavailable (%s)", type(exc).__name__)
        return None


def review_rows(sources: ReviewSources, owner_id: str) -> list[dict[str, Any]]:
    """Return the owner's batch review rows, stamped private/no-model."""
    if sources.batches is None:
        # No stager configured: an empty list ("no SnapTrade batches staged"),
        # not an error tile (#1693). Real stager errors still propagate.
        LOG.info("sync batches: no stager configured; empty state")
        return []
    batches: Sequence[StagedBatch] = [
        b
        for b in sources.batches.staged_batches(owner_id)
        if b.candidate.owner_id == owner_id
    ]
    slots = _slot_states(batches)
    rows = [
        (
            batch_row(b, None, slot_state=slots[i])
            if i in slots
            else batch_row(b, _state(sources, owner_id, b))
        )
        for i, b in enumerate(batches)
    ]
    LOG.info("sync batches: review rows=%d", len(rows))
    if not rows:
        return []
    return ai_privacy.label(rows, [PROVIDER])


# -- widget ----------------------------------------------------------------------


def _col(name: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": name, "headerName": header, **kw}


BATCH_WIDGETS: dict[str, dict[str, Any]] = {
    WIDGET_ID: {
        "name": "API Sync Batches",
        "description": SOURCE_LABEL + ". Staged provider batches waiting for owner "
        "review, shown apart from uploaded files: scope, data date, counts, "
        "duplicates, corrections, unmatched and quarantined records and "
        "discrepancy classes, all masked. Approval binds the exact candidate "
        "hash; any change invalidates it. Approve, hold (final for this "
        "candidate unless the owner releases it; asks for confirmation), "
        "release a hold of this exact candidate, or reject through the "
        "owner-session decision route.",
        "category": "Documents & Review",
        "subCategory": "API sync batches",
        "type": "table",
        "endpoint": LIST_PATH.lstrip("/"),
        "gridData": {"w": 40, "h": 10},
        "refetchInterval": 60000,
        "disableRetrievalForCopilot": True,
        "params": [],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("source_type", "Source type", width=260),
                    _col("account", "Account"),
                    _col("scope", "Scope"),
                    _col("data_as_of", "Data as of"),
                    _col("retrieved_at", "Retrieved (UTC)"),
                    _col("coverage", "Coverage"),
                    _col("rows", "Rows", cellDataType="number"),
                    _col("duplicates", "Duplicates", cellDataType="number"),
                    _col("corrections", "Corrections", cellDataType="number"),
                    _col("cancellations", "Cancellations", cellDataType="number"),
                    _col("unmatched", "Unmatched", cellDataType="number"),
                    _col("quarantined", "Quarantined", cellDataType="number"),
                    _col("held_rows", "Held rows", cellDataType="number"),
                    _col("discrepancies", "Discrepancy classes", width=260),
                    _col("review_state", "Review", width=260),
                    _col("next_action", "Next action", width=260),
                    _col("candidate_sha256", "Candidate hash", width=200),
                    _col("batch_id", "Handle"),
                ],
            }
        },
    }
}


# -- routes ----------------------------------------------------------------------


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > BODY_LIMIT:
        raise HTTPException(413, {"message": "request too large"})
    try:
        body = json.loads(raw or b"{}")
    except ValueError as exc:
        raise HTTPException(400, {"message": "invalid JSON"}) from exc
    if not isinstance(body, dict):
        raise HTTPException(400, {"message": "invalid JSON"})
    return body


def _find(sources: ReviewSources, owner_id: str, handle: str) -> StagedBatch:
    if sources.batches is None or sources.decisions is None:
        raise HTTPException(
            503,
            {"message": "API sync batch review not configured", **NOT_CONFIGURED_503},
        )
    if not BATCH_ID.fullmatch(handle):
        raise HTTPException(404, {"message": "unknown batch"})
    slot = [
        b
        for b in sources.batches.staged_batches(owner_id)
        if b.candidate.owner_id == owner_id and batch_id(b.candidate) == handle
    ]
    if not slot:
        raise HTTPException(404, {"message": "unknown batch"})
    # newest retrieval wins, independent of the source's order (#1626)
    states = _slot_states(slot)
    if NOT_REVIEWABLE in states.values():
        LOG.info("sync batches: decision refused (naive_timestamp)")
        raise _refused("naive_timestamp")
    latest = {
        b.candidate.candidate_sha256: b for i, b in enumerate(slot) if i not in states
    }
    if len(latest) != 1:
        LOG.info("sync batches: decision refused (ambiguous_batch)")
        raise _refused("ambiguous_batch")
    return next(iter(latest.values()))


class _NaiveTimestamp(ValueError):
    """A retrieval time without a timezone (never read as local time)."""


def _aware(value: Any) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _retrieved(batch: StagedBatch) -> datetime:
    at = batch.candidate.observed_at
    if not _aware(at):
        raise _NaiveTimestamp("naive_timestamp")
    return at.astimezone(timezone.utc)


def _slot_states(batches: Sequence[StagedBatch]) -> dict[int, str]:
    """Return the slot state of every non-current batch, by index (#1626).

    Batches share a slot when they share a :func:`batch_id`. In each slot the
    newest retrieval time is current; an older candidate is :data:`SUPERSEDED`;
    two different candidates at the newest time are both :data:`AMBIGUOUS`
    (the same candidate listed twice is not). A slot with a naive retrieval
    time is :data:`NOT_REVIEWABLE` as a whole. Indexes not in the result are
    current. :func:`_find` and :func:`review_rows` both use this rule.
    """
    slots: dict[str, list[int]] = {}
    for i, b in enumerate(batches):
        slots.setdefault(batch_id(b.candidate), []).append(i)
    out: dict[int, str] = {}
    for members in slots.values():
        try:
            at = {i: _retrieved(batches[i]) for i in members}
        except _NaiveTimestamp:
            out.update(dict.fromkeys(members, NOT_REVIEWABLE))
            continue
        newest = max(at.values())
        hashes = {
            batches[i].candidate.candidate_sha256 for i in members if at[i] == newest
        }
        for i in members:
            if at[i] != newest:
                out[i] = SUPERSEDED
            elif len(hashes) > 1:
                out[i] = AMBIGUOUS
    return out


def _refused(code: str) -> HTTPException:
    return HTTPException(409, {"message": "decision refused", "reason": code})


def register(
    app: FastAPI,
    get_sources: Callable[[], ReviewSources],
    sessions: owner_auth.OwnerSessions,
) -> None:
    """Add the batch review list and the owner-gated decision route."""

    def checked(provider: str) -> None:
        if provider not in PROVIDERS or provider != PROVIDER:
            raise HTTPException(404, {"message": "unknown connector"})

    @app.get(LIST_ROUTE)
    def batches(provider: str) -> list[dict[str, Any]]:
        checked(provider)
        return review_rows(get_sources(), owner_auth.configured_owner_id())

    @app.post(DECISION_ROUTE)
    async def decide(provider: str, batch_id: str, request: Request) -> dict[str, Any]:
        # Owner session + CSRF first: nothing is read before authority is shown.
        who = owner_auth.require_owner(request, sessions)
        checked(provider)
        body = await _body(request)
        action = body.get("action")
        reviewed = body.get("candidate_sha256")
        if not isinstance(action, str) or action not in od.ACTIONS:
            raise HTTPException(
                422,
                {"message": f"choose approve, {HOLD_LABEL}, release or reject"},
            )
        if not isinstance(reviewed, str) or not _SHA.fullmatch(reviewed):
            raise HTTPException(422, {"message": "candidate_sha256 is required"})
        if action == "hold" and body.get("confirm_final") is not True:
            # confirm step: a hold stays until the owner releases it
            raise HTTPException(
                409,
                {
                    "message": f"a hold is {FINAL}; resend with "
                    "confirm_final=true to confirm",
                    "reason": "confirm_required",
                },
            )
        sources = get_sources()
        batch = _find(sources, who, batch_id)
        c = batch.candidate
        if reviewed != c.candidate_sha256:
            LOG.info("sync batches: decision refused (candidate_changed)")
            raise _refused("candidate_changed")
        if action == "approve" and blocked_reason(c):
            LOG.info("sync batches: decision refused (not_publishable)")
            raise _refused("not_publishable")
        store = sources.decisions
        if store is None:  # _find checked; keeps the type narrow
            raise HTTPException(
                503,
                {
                    "message": "API sync batch review not configured",
                    **NOT_CONFIGURED_503,
                },
            )
        req = od.OwnerDecisionRequest(
            owner_id=who,
            action=action,
            reviewed_sha256=reviewed,
            source_kind=c.source_kind,
            candidate_epoch=c.policy_epoch,
            targets=targets(c),
        )
        try:
            report = store.record(req)
        except od.OwnerDecisionRefused as exc:
            raise _refused(exc.code) from exc
        except (
            Exception
        ) as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            LOG.warning("sync batches: decision store failed (%s)", type(exc).__name__)
            raise HTTPException(
                503,
                {
                    "message": "decision store unavailable; nothing recorded",
                    **UNAVAILABLE_503,
                },
            ) from exc
        return {
            "message": f"{action} recorded for the reviewed candidate",
            "decision": report.outcome,
            "rows": len(report.decision_ids),
            "inserted": report.counts.get("inserted", 0),
            "policy_epoch": report.policy_epoch,
        }
