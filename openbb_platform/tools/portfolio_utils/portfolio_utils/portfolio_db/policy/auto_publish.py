"""Automatic publication gate: explicit policy versions, exceptions back to review.

FS-037 (#1578); PRD FR-034, US-05, AT-16, D4 and 11.4. Automatic publication
is **off by default** and stays manual first (D4) until the owner's G4 gate
(#1581): nothing here auto-publishes unless both hold:

1. ``PDP_AUTO_PUBLISH_ENABLED=1`` is set for the process (:func:`enabled`); it
   is unset in every shipped config;
2. the owner created a **policy version** (:mod:`.owner_policies`, owner
   session + CSRF) that binds this exact account and resource.

**Policy version.** One owner create call writes one ``approval_policies`` row
per bound (account, resource, mode) in one transaction and bumps the owner's
policy epoch; the new epoch is the version number (``policy_epoch`` of those
rows). Each row's ``tolerance`` JSON holds the :class:`PolicyBinding`: source
kind, adapter and normalizer versions (the schema the owner approved), the
consent policy id (the permission the owner approved) and the pause limits.
``migrate_auto_publish`` makes an auto row without an explicit account
impossible, an ended row final and ``ended_reason`` a fixed vocabulary
(``paused:*`` only on auto rows).

**Exceptions go back to review.** :func:`evaluate` compares the batch with the
binding. Each of these **pauses the scope** (all open auto rows for this
account and resource are ended with ``ended_reason='paused:<class>'``) and the
batch is routed to owner review (no automatic decision is written for it):

* ``schema_change`` source kind, adapter or normalizer version differ;
* ``permission_change`` the active consent is not the bound one (revoked,
  replaced, or more than one active);
* ``capability_change`` the active consent no longer approves the resource;
* ``material_correction`` corrections in the batch ``>=`` the bound limit
  (default 1: any correction);
* ``threshold_breach`` the engine (FS-027) found a value-threshold or semantic
  mismatch (``>= 1`` such decision), or the batch has ``>=`` the bound row limit;
* ``unversioned_policy`` / ``ambiguous_policy`` an open auto row without a
  valid binding, or more than one open row of one mode.

A **new account** (no open auto policy names it) and a resource the owner did
not bind route to review without pausing anything: there is nothing to pause.
All limits compare with ``>=``.

**Revocation** (:mod:`.owner_policies`) ends the version's rows and bumps the
epoch in one transaction under the epoch's ``FOR UPDATE`` lock. A publish that
began earlier holds the epoch ``FOR SHARE`` until it commits, so the revoke
waits for it; any publish or decision persist that starts afterwards sees the
new epoch and refuses a candidate or approval from the old one
(``policy_epoch_changed``, publishers #1569/#1570 and persister #1606).

**Clean batches** go to the #1606 persister with the bound policy ids; it
re-checks, in its own transaction, the epoch and that each policy is still
open and names this exact account, so a pause or revoke that lands in between
still wins. A pause does not bump the epoch, so the publishers (#1569/#1570)
also re-read an ``auto_policy`` decision's policy row ``FOR SHARE`` and refuse
(``approval_policy_ended``) once it has ended: a decision persisted before a
pause never publishes after it.

**Known gaps.** Snapshot corrections are not detected yet
(:func:`snapshot_facts` sets ``corrections=0``), so a positions restatement
does not pause the scope on ``material_correction``; the row limit and engine
breaches still apply. There is no production caller of the gate yet: only
tests call :func:`auto_publish_activities` / :func:`auto_publish_snapshot`
until a scheduler wires them in (and G4, #1581, enables them).

Runs as ``pdp_reconciler`` (``PDP_RECONCILER_DB_*``): SELECT on
``approval_policies`` and ``policy_epochs``, column UPDATE
``(effective_to, ended_reason)`` on ``approval_policies`` (the trigger only
lets it end an open row) and column SELECT on ``consent_policies``. Dry run
unless ``apply=True``. Logs carry counts, classes and error classes only.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..publish import (
    activities as _act,
    decisions as _dp,
    snapshots as _snap,
)
from ..reconciliation.types import (
    CLASS_ARITHMETIC,
    CLASS_SEMANTIC,
    RESOURCE_ACTIVITIES,
    RESOURCE_POSITIONS,
    Evidence,
    ReconciliationResult,
    SnapshotEvidence,
)

logger = logging.getLogger(__name__)

ENABLE_ENV = "PDP_AUTO_PUBLISH_ENABLED"
TOLERANCE_MODE = _dp.AUTO_MODE
CANCEL_MODE = _dp.CANCEL_MODE
AUTO_MODES = (TOLERANCE_MODE, CANCEL_MODE)
BINDING_KIND = "fs037-auto-publish/1"
# publisher resource -> consent resource (connector_control.APPROVABLE_RESOURCES)
CONSENT_RESOURCE = {
    "activities": "transactions",
    "positions": "positions",
    "balances": "balances",
}
# engine classes that cross a PRD 11.4 threshold or break semantics
BREACH_CLASSES = frozenset({CLASS_ARITHMETIC, CLASS_SEMANTIC})
DEFAULT_PAUSE_AT_ROWS = 1000
DEFAULT_PAUSE_AT_CORRECTIONS = 1
MAX_LIMIT = 1_000_000

ROUTE_AUTO = "auto"
ROUTE_REVIEW = "owner_review"

EXC_DISABLED = "auto_publish_disabled"
EXC_NEW_ACCOUNT = "new_account"
EXC_NOT_BOUND = "scope_not_bound"
EXC_SCHEMA = "schema_change"
EXC_PERMISSION = "permission_change"
EXC_CAPABILITY = "capability_change"
EXC_CORRECTION = "material_correction"
EXC_THRESHOLD = "threshold_breach"
EXC_UNVERSIONED = "unversioned_policy"
EXC_AMBIGUOUS = "ambiguous_policy"
PAUSING = frozenset(
    {
        EXC_SCHEMA,
        EXC_PERMISSION,
        EXC_CAPABILITY,
        EXC_CORRECTION,
        EXC_THRESHOLD,
        EXC_UNVERSIONED,
        EXC_AMBIGUOUS,
    }
)
PAUSE_PREFIX = "paused:"
ENDED_REVOKED = "revoked_by_owner"
ENDED_SUPERSEDED = "superseded"

_MODES_SQL = "('auto_within_tolerance', 'auto_source_cancellation')"
SQL_SCOPE_POLICIES = (
    "SELECT id, mode, tolerance, effective_from FROM approval_policies "  # noqa: S608
    "WHERE owner_id = %s AND account_id = %s AND resource = %s "
    f"AND mode IN {_MODES_SQL} AND effective_to IS NULL ORDER BY id FOR UPDATE"
)
SQL_ACCOUNT_BOUND = (
    "SELECT COUNT(*) FROM approval_policies WHERE owner_id = %s "  # noqa: S608
    f"AND account_id = %s AND mode IN {_MODES_SQL} AND effective_to IS NULL"
)
SQL_ACTIVE_CONSENTS = (
    "SELECT id, approved_resources FROM consent_policies WHERE owner_id = %s "
    "AND provider = %s AND revoked_at IS NULL FOR SHARE"
)
SQL_END_POLICY = (
    "UPDATE approval_policies SET effective_to = %s, ended_reason = %s "
    "WHERE owner_id = %s AND id = %s AND effective_to IS NULL"
)


class AutoPublishRefused(ValueError):
    """Nothing was written. ``code`` is a short reason code (no values)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when ``PDP_AUTO_PUBLISH_ENABLED`` is exactly ``1``."""
    return (os.environ if env is None else env).get(ENABLE_ENV, "") == "1"


def _limit(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("limit must be an integer")
    if not 1 <= value <= MAX_LIMIT:
        raise ValueError("limit out of range")
    return value


@dataclass(frozen=True)
class PolicyBinding:
    """What one policy version approved (``approval_policies.tolerance`` JSON)."""

    source_kind: str
    adapter_version: str
    normalizer_version: str
    consent_policy_id: str
    pause_at_rows: int = DEFAULT_PAUSE_AT_ROWS
    pause_at_corrections: int = DEFAULT_PAUSE_AT_CORRECTIONS

    def __post_init__(self) -> None:
        """Refuse empty or long text and out-of-range limits."""
        for name in (
            "source_kind",
            "adapter_version",
            "normalizer_version",
            "consent_policy_id",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or len(value) > 64:
                raise ValueError(f"invalid binding field: {name}")
        _limit(self.pause_at_rows)
        _limit(self.pause_at_corrections)

    def to_json(self) -> str:
        """Canonical JSON for the ``tolerance`` column."""
        return json.dumps(
            {
                "kind": BINDING_KIND,
                "source_kind": self.source_kind,
                "adapter_version": self.adapter_version,
                "normalizer_version": self.normalizer_version,
                "consent_policy_id": self.consent_policy_id,
                "pause_at_rows": self.pause_at_rows,
                "pause_at_corrections": self.pause_at_corrections,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: Any) -> PolicyBinding | None:
        """Parse a stored binding; ``None`` when absent or not a valid binding."""
        try:
            data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if not isinstance(data, dict) or data.get("kind") != BINDING_KIND:
                return None
            return cls(
                source_kind=data["source_kind"],
                adapter_version=data["adapter_version"],
                normalizer_version=data["normalizer_version"],
                consent_policy_id=data["consent_policy_id"],
                pause_at_rows=data["pause_at_rows"],
                pause_at_corrections=data["pause_at_corrections"],
            )
        except (ValueError, KeyError, TypeError):
            return None


@dataclass(frozen=True)
class BatchFacts:
    """Counts and versions of one candidate (no values)."""

    account_id: str
    resource: str
    source_kind: str
    adapter_version: str
    normalizer_version: str
    rows: int
    corrections: int
    breaches: int


@dataclass(frozen=True)
class ScopePolicy:
    """One open auto row of the scope."""

    id: str
    mode: str
    binding: PolicyBinding | None


@dataclass(frozen=True)
class Consent:
    """The active consent: its id and approved resources."""

    id: str
    resources: frozenset[str]


@dataclass(frozen=True)
class AutoPublishReport:
    """Where the batch went and why (classes and ids only)."""

    route: str
    exceptions: tuple[str, ...]
    paused: tuple[str, ...]
    applied: bool
    persist: _dp.PersistReport | None = None


def _breaches(result: ReconciliationResult, resource: str, source_account: str) -> int:
    return sum(
        1
        for d in result.decisions
        if d.resource == resource
        and d.account_id == source_account
        and d.discrepancy_class in BREACH_CLASSES
    )


def activity_facts(
    candidate: _act.ActivityCandidate,
    result: ReconciliationResult,
    source_account_id: str,
) -> BatchFacts:
    """Facts of an activity candidate: a correction supersedes a revision."""
    corrections = sum(
        1
        for r in candidate.rows
        if r.supersedes_content_sha256 is not None
        and r.lifecycle == _act.LIFECYCLE_ACTIVE
    )
    return BatchFacts(
        account_id=candidate.account_id,
        resource=RESOURCE_ACTIVITIES,
        source_kind=candidate.source_kind,
        adapter_version=candidate.adapter_version,
        normalizer_version=candidate.normalizer_version,
        rows=len(candidate.rows),
        corrections=corrections,
        breaches=_breaches(result, RESOURCE_ACTIVITIES, source_account_id),
    )


def snapshot_facts(
    candidate: _snap.SnapshotCandidate,
    result: ReconciliationResult,
    source_account_id: str,
) -> BatchFacts:
    """Facts of a positions or balances snapshot candidate."""
    return BatchFacts(
        account_id=candidate.account_id,
        resource=candidate.resource,
        source_kind=candidate.source_kind,
        adapter_version=candidate.adapter_version,
        normalizer_version=candidate.normalizer_version,
        rows=len(candidate.rows),
        # not detected yet: a positions restatement does not pause (module doc)
        corrections=0,
        breaches=_breaches(result, candidate.resource, source_account_id),
    )


def _binding_exceptions(
    facts: BatchFacts, b: PolicyBinding, consents: Sequence[Consent]
) -> set[str]:
    out: set[str] = set()
    if (b.source_kind, b.adapter_version, b.normalizer_version) != (
        facts.source_kind,
        facts.adapter_version,
        facts.normalizer_version,
    ):
        out.add(EXC_SCHEMA)
    if len(consents) != 1 or consents[0].id != b.consent_policy_id:
        out.add(EXC_PERMISSION)
    elif CONSENT_RESOURCE.get(facts.resource) not in consents[0].resources:
        out.add(EXC_CAPABILITY)
    if facts.corrections >= b.pause_at_corrections:
        out.add(EXC_CORRECTION)
    if facts.breaches >= 1 or facts.rows >= b.pause_at_rows:
        out.add(EXC_THRESHOLD)
    return out


def evaluate(
    facts: BatchFacts,
    policies: Sequence[ScopePolicy],
    consents: Sequence[Consent],
    *,
    account_bound: bool,
) -> tuple[str, ...]:
    """Exception classes for one batch against its scope's open policies.

    Empty means the batch may go to the persister under the bound policies.
    """
    if not any(p.mode == TOLERANCE_MODE for p in policies):
        return (EXC_NOT_BOUND if account_bound else EXC_NEW_ACCOUNT,)
    out: set[str] = set()
    for mode in AUTO_MODES:
        if sum(1 for p in policies if p.mode == mode) > 1:
            out.add(EXC_AMBIGUOUS)
    for p in policies:
        if p.binding is None:
            out.add(EXC_UNVERSIONED)
        else:
            out |= _binding_exceptions(facts, p.binding, consents)
    return tuple(sorted(out))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _consents(rows: Iterable[Any]) -> list[Consent]:
    out = []
    for cid, raw in rows:
        try:
            items = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except ValueError:
            items = None
        resources = (
            frozenset(str(i) for i in items) if isinstance(items, list) else frozenset()
        )
        out.append(Consent(str(cid), resources))
    return out


def _gate_txn(  # pylint: disable=too-many-arguments
    conn: Any,
    cur: Any,
    facts: BatchFacts,
    *,
    owner_id: str,
    epoch: int,
    at: datetime,
) -> tuple[tuple[str, ...], list[ScopePolicy], tuple[str, ...]]:
    cur.execute(_snap.SQL_ISOLATION)
    conn.begin()
    current = _dp._current_epoch(cur, owner_id)  # pylint: disable=protected-access
    if current != epoch:
        raise AutoPublishRefused("policy_epoch_changed")
    cur.execute(SQL_SCOPE_POLICIES, (owner_id, facts.account_id, facts.resource))
    naive = _snap._db_ts(at)  # pylint: disable=protected-access
    policies = [
        ScopePolicy(str(pid), str(mode), PolicyBinding.from_json(tol))
        for pid, mode, tol, start in cur.fetchall()
        if _dp._naive(start) <= naive  # pylint: disable=protected-access
    ]
    cur.execute(SQL_ACCOUNT_BOUND, (owner_id, facts.account_id))
    row = cur.fetchone()
    account_bound = bool(row and int(row[0]) > 0)
    provider = _snap.FENCED_SOURCES.get(facts.source_kind, facts.source_kind)
    cur.execute(SQL_ACTIVE_CONSENTS, (owner_id, provider))
    consents = _consents(cur.fetchall())
    exceptions = evaluate(facts, policies, consents, account_bound=account_bound)
    pausing = sorted(set(exceptions) & PAUSING)
    paused: tuple[str, ...] = ()
    if pausing and policies:
        reason = PAUSE_PREFIX + pausing[0]
        for p in policies:
            cur.execute(SQL_END_POLICY, (naive, reason, owner_id, p.id))
        paused = tuple(p.id for p in policies)
    return exceptions, policies, paused


def _gate(  # pylint: disable=too-many-arguments
    conn: Any,
    facts: BatchFacts,
    *,
    owner_id: str,
    epoch: int,
    apply: bool,
    database: str,
    at: datetime,
) -> tuple[tuple[str, ...], list[ScopePolicy], tuple[str, ...]]:
    cur = conn.cursor()
    try:
        _snap._check_session(cur, database)  # pylint: disable=protected-access
        out = _gate_txn(conn, cur, facts, owner_id=owner_id, epoch=epoch, at=at)
        if apply and out[2]:
            conn.commit()
        else:
            _snap._rollback(conn)  # pylint: disable=protected-access
        return out
    except (_snap.PublishRefused, _dp.PersistRefused) as exc:
        _snap._rollback(conn)  # pylint: disable=protected-access
        raise AutoPublishRefused(exc.code) from None
    except AutoPublishRefused:
        _snap._rollback(conn)  # pylint: disable=protected-access
        raise
    except BaseException:
        _snap._rollback(conn)  # pylint: disable=protected-access
        raise


def _route(  # pylint: disable=too-many-arguments
    conn: Any,
    facts: BatchFacts,
    *,
    owner_id: str,
    epoch: int,
    apply: bool,
    database: str,
    now: Callable[[], datetime],
    env: Mapping[str, str] | None,
) -> tuple[AutoPublishReport | None, dict[str, str | None]]:
    if not enabled(env):
        logger.info("auto publish: owner_review (%s)", EXC_DISABLED)
        return AutoPublishReport(ROUTE_REVIEW, (EXC_DISABLED,), (), apply), {}
    at = now()
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise AutoPublishRefused("naive_timestamp")
    exceptions, policies, paused = _gate(
        conn,
        facts,
        owner_id=owner_id,
        epoch=epoch,
        apply=apply,
        database=database,
        at=at,
    )
    if exceptions:
        logger.info(
            "auto publish: owner_review exceptions=%s paused=%d",
            list(exceptions),
            len(paused),
        )
        return AutoPublishReport(ROUTE_REVIEW, exceptions, paused, apply), {}
    ids: dict[str, str | None] = {m: None for m in AUTO_MODES}
    for p in policies:
        ids[p.mode] = p.id
    return None, ids


def auto_publish_activities(  # pylint: disable=too-many-arguments
    conn: Any,
    result: ReconciliationResult,
    evidence: Iterable[Evidence],
    candidate: _act.ActivityCandidate,
    *,
    source_account_id: str,
    apply: bool = False,
    database: str = _dp.PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
    env: Mapping[str, str] | None = None,
) -> AutoPublishReport:
    """Gate an activity candidate, then persist its automatic decisions.

    Returns ``route='owner_review'`` with the exception classes (and any paused
    policy ids) or ``route='auto'`` with the #1606 persister report.
    """
    facts = activity_facts(candidate, result, source_account_id)
    report, ids = _route(
        conn,
        facts,
        owner_id=candidate.owner_id,
        epoch=candidate.policy_epoch,
        apply=apply,
        database=database,
        now=now,
        env=env,
    )
    if report is not None:
        return report
    persisted = _dp.persist_activity_decisions(
        conn,
        result,
        evidence,
        candidate,
        source_account_id=source_account_id,
        approval_policy_id=ids[TOLERANCE_MODE],
        cancellation_policy_id=ids[CANCEL_MODE],
        apply=apply,
        database=database,
        now=now,
    )
    return AutoPublishReport(ROUTE_AUTO, (), (), apply, persisted)


def auto_publish_snapshot(  # pylint: disable=too-many-arguments
    conn: Any,
    result: ReconciliationResult,
    snapshot: SnapshotEvidence,
    candidate: _snap.SnapshotCandidate,
    *,
    source_account_id: str,
    apply: bool = False,
    database: str = _dp.PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
    env: Mapping[str, str] | None = None,
) -> AutoPublishReport:
    """Gate a positions snapshot candidate, then persist its automatic decision."""
    if candidate.resource != RESOURCE_POSITIONS:
        # the #1606 persister binds positions snapshots only
        raise AutoPublishRefused("unsupported_resource")
    facts = snapshot_facts(candidate, result, source_account_id)
    report, ids = _route(
        conn,
        facts,
        owner_id=candidate.owner_id,
        epoch=candidate.policy_epoch,
        apply=apply,
        database=database,
        now=now,
        env=env,
    )
    if report is not None:
        return report
    persisted = _dp.persist_snapshot_decision(
        conn,
        result,
        snapshot,
        candidate,
        source_account_id=source_account_id,
        approval_policy_id=ids[TOLERANCE_MODE],
        apply=apply,
        database=database,
        now=now,
    )
    return AutoPublishReport(ROUTE_AUTO, (), (), apply, persisted)
