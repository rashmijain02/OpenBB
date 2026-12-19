"""Persist FS-027 reconciliation decisions keyed by publisher ``revision_ref`` (#1606).

The FS-027 engine (``reconciliation.engine``) decides per evidence id
(``fact_key#rN``) or snapshot id. The publishers (#1569, #1570) accept a
``reconciliation_decisions`` row only when its ``candidate_ref`` is *their*
ref (:meth:`ActivityCandidate.revision_ref`, :attr:`SnapshotCandidate.candidate_ref`).
This module joins the two. It takes the publisher candidate itself, derives
every ref from it and checks each one against the engine before writing:

* **Binding is derived, never supplied.** :func:`persist_activity_decisions`
  maps each candidate row to the engine fact through its lineage key
  (``<source>:<binding>:<rest>`` -> fact key ``<source>:<rest>``, see
  :func:`lineage_fact_key`). It picks the engine's current revision of that fact
  from the evidence, then requires the same source and account (on the evidence
  and on the decision), the same lifecycle (cancelled or active), trade date,
  currency and exact amount, and a revision above 1 for a correction. An approval
  for revision ``n`` can therefore never be bound to revision ``n+1``, to another
  lineage, or to another account. :func:`persist_snapshot_decision` checks
  source, account, as-of date, completeness and the exact row multiset (units,
  market value, currency). Any mismatch refuses the whole call.
* **Role** ``pdp_reconciler`` (``PDP_RECONCILER_DB_*``): SELECT, INSERT on
  ``reconciliation_decisions``; SELECT on ``approval_policies`` and
  ``policy_epochs``. No UPDATE and no DELETE, so a persisted row is never
  rewritten. It is the only automated decision writer; ``pdp_publisher`` only
  reads decisions. Grants come from ``migrate_publication`` / ``migrate_compat``
  ``--emit-grants``.
* **Dry run by default.** Without ``apply=True`` the plan runs inside a
  transaction that is rolled back: nothing is written.
* **Deterministic and idempotent.** The row id is a UUIDv5 over owner, ref, the
  engine's content-addressed ``decision_id``, the policy epoch, the approval
  policy used and the source kind. A re-run writes nothing; a racing duplicate
  (1062) retries and resolves to ``existing``.
* **Owner decisions win.** If any ``decided_by='owner'`` row names the ref, the
  persister writes nothing: an owner rejection or hold is kept and never
  approved, whatever batch it was given to (#1606, most restrictive wins),
  unless the owner released the hold for this candidate's hash (#1626). An
  owner acceptance is returned as the approval only when it is at the current
  epoch **and** its ``owner_review_sha256`` equals this candidate's
  ``candidate_sha256`` (#1626): an approval the owner gave to another batch
  sharing the ref is never handed to the publisher (which would refuse it with
  ``approval_hash_mismatch``). With no matching acceptance the ref is
  ``owner_pending``. Several matching acceptances resolve to the lowest id.
  A row that declares a header change (``header_change``, a supersession,
  #1607) is always ``owner_pending`` until the owner accepts it: no automatic
  row is ever written for it, whatever the engine decided. Its trade date is
  the corrected one, so it is compared with the engine's current revision
  like any correction.
  Only ``auto_policy`` rows are written, never an owner row.

  **Any other stager** that builds the publisher's ``approvals`` map (or a
  snapshot ``approval_ref``) from owner rows must select them the same way:
  accepted, current epoch, ``owner_review_sha256 == candidate_sha256``, no
  owner rejection on the ref, and no owner hold the owner has not released
  for that hash (``snapshots.owner_hold_blocks``).
* **Holds stick.** An engine acceptance is not written for a ref that already has
  a non-accepted ``auto_policy`` row; only an owner decision releases it. Held
  rows are written without a policy (the trigger allows ``deferred`` alone).
* **Policies by kind.** An accepted (or non-cancellation rejected) row needs a
  current ``auto_within_tolerance`` policy. A source cancellation is not a
  tolerance match: it is written only under a current, separate
  ``auto_source_cancellation`` policy (off by default; owner G2 item). Without
  one it is reported ``owner_pending`` and the owner's own ``accepted`` decision
  on the cancelled revision publishes it.
* **Only publishable acceptances.** An acceptance that merely attaches evidence
  to another fact (not in ``result.facts``) is not written (``not_publishable``).
* **Policy epoch** is re-read with ``FOR SHARE`` inside the transaction, must
  equal the candidate's epoch and is recorded on every row.

The publishers re-check, under a locking read in their own transaction, that no
hold or rejection names the ref (an owner decision recorded after this call wins).
Logs and exceptions carry codes and counts only; the report hides its keys from
``repr``.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .._migrate import default_connect
from ..reconciliation.engine import (
    _effective_revisions,  # pylint: disable=protected-access
)
from ..reconciliation.types import (
    CLASS_CANCELLED,
    DECIDED_AUTO,
    DECIDED_OWNER,
    OUTCOME_ACCEPTED,
    OUTCOME_NEEDS_REVIEW,
    OUTCOME_REJECTED,
    RESOURCE_ACTIVITIES,
    RESOURCE_POSITIONS,
    STATUS_CANCELLED,
    Decision,
    Evidence,
    ReconciliationResult,
    SnapshotEvidence,
    canon_amount,
    sha256_json,
)
from . import (
    activities as _act,
    snapshots as _snap,
)

logger = logging.getLogger(__name__)

PERSISTER_VERSION = "portfolio-db-decision-persister/2"
PORTFOLIO_DATABASE = _snap.PORTFOLIO_DATABASE
REFUSED_DATABASES = _snap.REFUSED_DATABASES
ENV_PREFIX = "PDP_RECONCILER_DB_"
AUTO_MODE = "auto_within_tolerance"
CANCEL_MODE = "auto_source_cancellation"
# fixed namespace so ids are stable across hosts and runs
ID_NAMESPACE = uuid.UUID("6f1c5e0a-1606-5a7e-9d1c-0c4a5e1f1606")

_DB_OUTCOME = {
    OUTCOME_ACCEPTED: "accepted",
    OUTCOME_NEEDS_REVIEW: "deferred",
    OUTCOME_REJECTED: "rejected",
}

# statuses (per publisher key)
ST_APPROVED = "approved"
ST_CANCELLATION = "cancellation"
ST_HELD = "held"
ST_REJECTED = "rejected"
ST_OWNER_ACCEPTED = "owner_accepted"
ST_OWNER_REJECTED = "owner_rejected"
ST_OWNER_PENDING = "owner_pending"
ST_NOT_PUBLISHABLE = "not_publishable"
STATUSES = (
    ST_APPROVED,
    ST_CANCELLATION,
    ST_HELD,
    ST_REJECTED,
    ST_OWNER_ACCEPTED,
    ST_OWNER_REJECTED,
    ST_OWNER_PENDING,
    ST_NOT_PUBLISHABLE,
)
ACTIONS = ("inserted", "existing", "skipped")
MAX_ATTEMPTS = 3

# ---- SQL (named so tests can dispatch on them) ----------------------------------

SQL_DATABASE = _snap.SQL_DATABASE
SQL_SQL_MODE = _snap.SQL_SQL_MODE
SQL_ISOLATION = _snap.SQL_ISOLATION
SQL_EPOCHS = _snap.SQL_EPOCHS
SQL_POLICY = (
    "SELECT mode, resource, account_id, effective_from, effective_to "
    "FROM approval_policies WHERE owner_id = %s AND id = %s FOR SHARE"
)
SQL_EXISTING = (
    "SELECT id, outcome, decided_by, policy_epoch, discrepancy_class, "
    "owner_review_sha256 "
    "FROM reconciliation_decisions WHERE owner_id = %s AND candidate_ref = %s "
    "ORDER BY id FOR SHARE"
)
INSERT_COLUMNS = (
    "id",
    "owner_id",
    "candidate_ref",
    "compared_source_kind",
    "tolerance",
    "discrepancy_class",
    "outcome",
    "decided_by",
    "approval_policy_id",
    "decided_at",
    "policy_epoch",
)
SQL_INSERT = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref, "
    "compared_source_kind, tolerance, discrepancy_class, outcome, decided_by, "
    "approval_policy_id, decided_at, policy_epoch) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


class PersistRefused(ValueError):
    """Nothing was written. ``code`` is a short reason code (no values)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PersistFailed(RuntimeError):
    """A database error; the transaction was rolled back and a retry is safe."""


@dataclass(frozen=True)
class PersistReport:
    """What one call did (or, in a dry run, would do).

    ``approvals`` and ``statuses`` are keyed like the publisher takes them
    (activities: ``lineage_key``; snapshots: ``candidate_ref``) and hidden from
    ``repr``.
    """

    applied: bool
    approvals: Mapping[str, str] = field(repr=False)
    statuses: Mapping[str, str] = field(repr=False)
    counts: Mapping[str, int]


@dataclass(frozen=True)
class _Bound:
    key: str  # publisher key (lineage_key or candidate_ref)
    ref: str  # reconciliation_decisions.candidate_ref
    decision: Decision
    owner_only: bool = False  # #1607: a header change needs the owner


@dataclass(frozen=True)
class _Plan:
    key: str
    status: str
    action: str
    row_id: str | None
    params: tuple | None = None
    policy: tuple[str, str] | None = None  # (policy id, required mode)


def decision_row_id(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    owner_id: str,
    revision_ref: str,
    decision: Decision,
    policy_epoch: int,
    approval_policy_id: str | None,
    source_kind: str,
) -> str:
    """Deterministic ``reconciliation_decisions.id`` for one engine decision."""
    key = sha256_json(
        [
            PERSISTER_VERSION,
            owner_id,
            revision_ref,
            decision.decision_id,
            policy_epoch,
            approval_policy_id,
            source_kind,
        ]
    )
    return str(uuid.uuid5(ID_NAMESPACE, key))


def lineage_fact_key(lineage_key: str) -> str:
    """FS-027 fact key of a publisher lineage key (drops the binding segment).

    ``snaptrade:<binding>:<account>:<identity>`` -> ``snaptrade:<account>:<identity>``
    (the SnapTrade adapter's fact key); ``<source>:<binding>:<rest>`` ->
    ``<source>:<rest>`` for the other sources.
    """
    parts = lineage_key.split(":", 2) if isinstance(lineage_key, str) else []
    if len(parts) != 3 or not all(parts):
        raise PersistRefused("invalid_lineage_key")
    return f"{parts[0]}:{parts[2]}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---- binding (pure): derive refs from the candidate, verify against the engine ----


def _one_decision(
    result: ReconciliationResult, candidate_ref: str, resource: str, account: str
) -> Decision:
    found = [
        d
        for d in result.decisions
        if d.candidate_ref == candidate_ref and d.resource == resource
    ]
    if not found:
        raise PersistRefused("decision_missing")
    if len(found) > 1:
        raise PersistRefused("decision_ambiguous")
    if found[0].account_id != account:
        raise PersistRefused("account_mismatch")
    return found[0]


def _current_evidence(evidence: tuple[Evidence, ...], fact_key: str) -> Evidence:
    revs = [e for e in evidence if e.fact_key == fact_key]
    if not revs:
        raise PersistRefused("evidence_missing")
    by_id: dict[str, Evidence] = {}
    for e in revs:
        prior = by_id.setdefault(e.evidence_id, e)
        if prior.content_hash != e.content_hash:
            raise PersistRefused("evidence_conflict")
    current, _ = _effective_revisions(list(by_id.values()))
    return current[0]


def _bind_activities(
    result: ReconciliationResult,
    evidence: Iterable[Evidence],
    c: _act.ActivityCandidate,
    source_account_id: str,
) -> list[_Bound]:
    if not isinstance(c, _act.ActivityCandidate):
        raise PersistRefused("invalid_candidate")
    try:
        _act.validate_candidate(c)
    except _snap.PublishRefused as exc:
        raise PersistRefused(exc.code) from None
    pool = tuple(e for e in evidence if e.resource == RESOURCE_ACTIVITIES)
    superseded = set(result.superseded_evidence_ids)
    out = []
    for r in c.rows:
        fact_key = lineage_fact_key(r.lineage_key)
        ev = _current_evidence(pool, fact_key)
        if ev.evidence_id in superseded:
            raise PersistRefused("revision_mismatch")
        if ev.source_kind != c.source_kind:
            raise PersistRefused("source_mismatch")
        if ev.account_id != source_account_id:
            raise PersistRefused("account_mismatch")
        if r.supersedes_content_sha256 is not None and ev.revision < 2:
            raise PersistRefused("revision_mismatch")  # a correction needs r2+
        if (
            (r.lifecycle == _act.LIFECYCLE_CANCELLED) != (ev.status == STATUS_CANCELLED)
            or r.trade_date != ev.effective_date
            or r.currency != ev.currency
            or canon_amount(r.amount) != canon_amount(ev.cash)
        ):
            raise PersistRefused("content_mismatch")
        d = _one_decision(
            result, ev.evidence_id, RESOURCE_ACTIVITIES, source_account_id
        )
        out.append(_Bound(r.lineage_key, c.revision_ref(r), d, r.header_change))
    return sorted(out, key=lambda b: b.ref)


def _position_shape(units, value, currency) -> list:
    return [canon_amount(units), canon_amount(value), currency]


def _bind_snapshot(
    result: ReconciliationResult,
    snapshot: SnapshotEvidence,
    c: _snap.SnapshotCandidate,
    source_account_id: str,
) -> list[_Bound]:
    if not isinstance(c, _snap.SnapshotCandidate) or not isinstance(
        snapshot, SnapshotEvidence
    ):
        raise PersistRefused("invalid_candidate")
    try:
        _snap.validate_candidate(c)
    except _snap.PublishRefused as exc:
        raise PersistRefused(exc.code) from None
    if c.resource != RESOURCE_POSITIONS or snapshot.resource != RESOURCE_POSITIONS:
        raise PersistRefused("unsupported_resource")
    if snapshot.source_kind != c.source_kind:
        raise PersistRefused("source_mismatch")
    if snapshot.account_id != source_account_id:
        raise PersistRefused("account_mismatch")
    mine = sorted(
        json.dumps(_position_shape(p.quantity, p.cash, p.currency))
        for p in snapshot.positions
    )
    theirs = sorted(
        json.dumps(_position_shape(p.units, p.market_value, p.currency))
        for p in c.positions
    )
    if (
        not snapshot.complete
        or snapshot.as_of != c.valid_as_of.date()
        or mine != theirs
    ):
        raise PersistRefused("content_mismatch")
    d = _one_decision(
        result, snapshot.snapshot_id, RESOURCE_POSITIONS, source_account_id
    )
    return [_Bound(c.candidate_ref, c.candidate_ref, d)]


# ---- database flow ----------------------------------------------------------------


def _check_session(cur: Any, database: str) -> None:
    try:
        _snap._check_session(cur, database)  # pylint: disable=protected-access
    except _snap.PublishRefused as exc:
        raise PersistRefused(exc.code) from None


def _current_epoch(cur: Any, owner_id: str) -> int:
    cur.execute(SQL_EPOCHS, (owner_id,))
    epochs = [int(r[0]) for r in cur.fetchall()]
    if not epochs:
        raise PersistRefused("no_policy_epoch")
    return max(epochs)


def _naive(value: Any) -> Any:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _check_policy(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-boolean-expressions
    cur: Any,
    ctx: dict[str, Any],
    policy_id: str,
    mode: str,
) -> None:
    cur.execute(SQL_POLICY, (ctx["owner_id"], policy_id))
    row = cur.fetchone()
    if row is None:
        raise PersistRefused("approval_policy_invalid")
    p_mode, p_resource, p_account, start, end = row
    at = _naive(ctx["now"])
    if (
        p_mode != mode
        or p_resource != ctx["resource"]
        # an auto policy binds an explicit account: NULL is no wildcard (#1578)
        or p_account != ctx["account_id"]
        or _naive(start) > at
        or (end is not None and _naive(end) <= at)
    ):
        raise PersistRefused("approval_policy_invalid")


def _status(d: Decision, fact_decisions: set[str]) -> str:
    if d.outcome == OUTCOME_ACCEPTED:
        return ST_APPROVED if d.decision_id in fact_decisions else ST_NOT_PUBLISHABLE
    if d.outcome == OUTCOME_REJECTED and d.discrepancy_class == CLASS_CANCELLED:
        return ST_CANCELLATION
    return ST_HELD if d.outcome == OUTCOME_NEEDS_REVIEW else ST_REJECTED


def _plan_owner(
    key: str, owner_rows: list[tuple], epoch: int, candidate_sha256: str
) -> _Plan:
    # rejections block whatever hash they carry (#1606); a hold blocks unless
    # the owner released it for *this* candidate hash, and only an acceptance
    # of this reviewed candidate is an approval (#1626)
    outcomes = {r[1] for r in owner_rows}
    if "rejected" in outcomes:
        return _Plan(key, ST_OWNER_REJECTED, "skipped", None)
    accepted = sorted(
        r[0]
        for r in owner_rows
        if r[1] == "accepted"
        and int(r[3]) == epoch
        and r[5] is not None
        and r[5] == candidate_sha256
    )
    held = _snap.owner_hold_blocks(
        [(r[1], r[2], r[5]) for r in owner_rows], candidate_sha256
    )
    if accepted and not held:
        return _Plan(key, ST_OWNER_ACCEPTED, "skipped", accepted[0])
    return _Plan(key, ST_OWNER_PENDING, "skipped", None)


def _policy_for(status: str, ctx: dict[str, Any]) -> tuple[str, str] | None:
    """(policy id, mode) a row needs, ``None`` for a held row; raise if missing."""
    if status == ST_HELD:
        return None
    if status == ST_CANCELLATION:
        pid = ctx["cancellation_policy_id"]
        return None if pid is None else (pid, CANCEL_MODE)
    if ctx["policy_id"] is None:
        raise PersistRefused("approval_policy_missing")
    return (ctx["policy_id"], AUTO_MODE)


def _plan_one(  # pylint: disable=too-many-return-statements
    cur: Any, b: _Bound, ctx: dict[str, Any], fact_decisions: set[str]
) -> _Plan:
    d = b.decision
    cur.execute(SQL_EXISTING, (ctx["owner_id"], b.ref))
    existing = [tuple(r) for r in cur.fetchall()]
    owner_rows = [r for r in existing if r[2] == DECIDED_OWNER]
    if owner_rows:
        return _plan_owner(b.key, owner_rows, ctx["epoch"], ctx["candidate_sha256"])
    if d.decided_by != DECIDED_AUTO or b.owner_only:
        # never forge an owner row; a header change (supersession, #1607) is
        # never approved by policy (owner decision G2)
        return _Plan(b.key, ST_OWNER_PENDING, "skipped", None)
    status = _status(d, fact_decisions)
    if status == ST_NOT_PUBLISHABLE:
        return _Plan(b.key, status, "skipped", None)
    policy = _policy_for(status, ctx)
    if status == ST_CANCELLATION and policy is None:
        return _Plan(b.key, ST_OWNER_PENDING, "skipped", None)  # manual first (D4)
    policy_id = None if policy is None else policy[0]
    row_id = decision_row_id(
        ctx["owner_id"], b.ref, d, ctx["epoch"], policy_id, ctx["source_kind"]
    )
    outcome = _DB_OUTCOME[d.outcome]
    mine = [r for r in existing if r[0] == row_id]
    if mine:
        r = mine[0]
        if (r[1], r[2], int(r[3]), r[4]) != (
            outcome,
            DECIDED_AUTO,
            ctx["epoch"],
            d.discrepancy_class,
        ):
            raise PersistRefused("decision_conflict")
        return _Plan(b.key, status, "existing", row_id, policy=policy)
    if outcome == "accepted" and any(r[1] != "accepted" for r in existing):
        return _Plan(b.key, ST_HELD, "skipped", None)  # released by the owner only
    if not d.tolerance:
        # #1645: the database refuses an auto_policy row without it (1644)
        raise PersistRefused("tolerance_missing")
    params = (
        row_id,
        ctx["owner_id"],
        b.ref,
        ctx["source_kind"],
        json.dumps(dict(d.tolerance), sort_keys=True),
        d.discrepancy_class,
        outcome,
        DECIDED_AUTO,
        policy_id,
        ctx["decided_at"],
        ctx["epoch"],
    )
    return _Plan(b.key, status, "inserted", row_id, params, policy)


def _run_txn(
    conn: Any,
    cur: Any,
    bound: list[_Bound],
    ctx: dict[str, Any],
    fact_decisions: set[str],
) -> list[_Plan]:
    cur.execute(SQL_ISOLATION)
    conn.begin()
    epoch = _current_epoch(cur, ctx["owner_id"])
    if epoch != ctx["epoch"]:
        raise PersistRefused("policy_epoch_changed")
    plans = [_plan_one(cur, b, ctx, fact_decisions) for b in bound]
    # every policy a written or reused row relies on must be current
    for pid, mode in sorted({p.policy for p in plans if p.policy is not None}):
        _check_policy(cur, ctx, pid, mode)
    for p in plans:
        if p.params is not None:
            cur.execute(SQL_INSERT, p.params)
    return plans


def _report(applied: bool, plans: Iterable[_Plan]) -> PersistReport:
    counts = {k: 0 for k in (*ACTIONS, *STATUSES)}
    approvals: dict[str, str] = {}
    statuses: dict[str, str] = {}
    for p in plans:
        counts[p.action] += 1
        counts[p.status] += 1
        statuses[p.key] = p.status
        if p.row_id and p.status in (ST_APPROVED, ST_CANCELLATION, ST_OWNER_ACCEPTED):
            approvals[p.key] = p.row_id
    return PersistReport(applied, approvals, statuses, counts)


def _persist(  # pylint: disable=too-many-arguments
    conn: Any,
    result: ReconciliationResult,
    bound: list[_Bound],
    *,
    ctx: dict[str, Any],
    apply: bool,
    database: str,
) -> PersistReport:
    fact_decisions = {f.decision_id for f in result.facts}
    cur = conn.cursor()
    _check_session(cur, database)
    for attempt in range(MAX_ATTEMPTS):
        try:
            plans = _run_txn(conn, cur, bound, ctx, fact_decisions)
            if apply:
                conn.commit()
            else:
                _snap._rollback(conn)  # pylint: disable=protected-access
        except PersistRefused as exc:
            _snap._rollback(conn)  # pylint: disable=protected-access
            logger.info("decision persist refused: %s", exc.code)
            raise
        except BaseException as exc:
            _snap._rollback(conn)  # pylint: disable=protected-access
            code = _snap._errno(exc)  # pylint: disable=protected-access
            retry = code in (_snap.ER_DUP_ENTRY, _snap.ER_LOCK_DEADLOCK)
            if retry and attempt < MAX_ATTEMPTS - 1:
                logger.info("decision persist errno=%s: retrying", code)
                continue
            db_errors = _snap._db_error_types()  # pylint: disable=protected-access
            if code is not None or isinstance(exc, db_errors):
                raise PersistFailed(
                    f"database error: {type(exc).__name__} errno={code}"
                ) from None
            raise
        report = _report(apply, plans)
        logger.info(
            "decision persist %s: %s",
            "applied" if apply else "dry_run",
            sorted((k, v) for k, v in report.counts.items() if v),
        )
        return report
    raise PersistFailed("retries_exhausted")  # pragma: no cover


def _context(  # pylint: disable=too-many-arguments
    *,
    owner_id: str,
    account_id: str,
    resource: str,
    source_kind: str,
    policy_epoch: int,
    candidate_sha256: str,
    approval_policy_id: str | None,
    cancellation_policy_id: str | None,
    now: Callable[[], datetime],
) -> dict[str, Any]:
    for pid in (approval_policy_id, cancellation_policy_id):
        if pid is not None:
            try:
                _snap._check_id(pid)  # pylint: disable=protected-access
            except _snap.PublishRefused as exc:
                raise PersistRefused(exc.code) from None
    at = now()
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise PersistRefused("naive_timestamp")
    return {
        "owner_id": owner_id,
        "account_id": account_id,
        "resource": resource,
        "source_kind": source_kind,
        "epoch": policy_epoch,
        "candidate_sha256": candidate_sha256,
        "policy_id": approval_policy_id,
        "cancellation_policy_id": cancellation_policy_id,
        "now": at,
        "decided_at": _naive(at),
    }


def persist_activity_decisions(  # pylint: disable=too-many-arguments
    conn: Any,
    result: ReconciliationResult,
    evidence: Iterable[Evidence],
    candidate: _act.ActivityCandidate,
    *,
    source_account_id: str,
    approval_policy_id: str | None = None,
    cancellation_policy_id: str | None = None,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
) -> PersistReport:
    """Persist the engine decisions for every row of an activity candidate.

    ``evidence`` is the engine's input (``result`` came from it);
    ``source_account_id`` is the source account the engine saw. Returns the
    approval map ``lineage_key -> reconciliation_decisions.id`` that
    :func:`~.activities.publish_activities` takes. Dry run unless ``apply=True``.
    Raises :class:`PersistRefused` (nothing written) or :class:`PersistFailed`.
    """
    bound = _bind_activities(result, tuple(evidence), candidate, source_account_id)
    ctx = _context(
        owner_id=candidate.owner_id,
        account_id=candidate.account_id,
        resource=RESOURCE_ACTIVITIES,
        source_kind=candidate.source_kind,
        policy_epoch=candidate.policy_epoch,
        candidate_sha256=candidate.candidate_sha256,
        approval_policy_id=approval_policy_id,
        cancellation_policy_id=cancellation_policy_id,
        now=now,
    )
    return _persist(conn, result, bound, ctx=ctx, apply=apply, database=database)


def persist_snapshot_decision(  # pylint: disable=too-many-arguments
    conn: Any,
    result: ReconciliationResult,
    snapshot: SnapshotEvidence,
    candidate: _snap.SnapshotCandidate,
    *,
    source_account_id: str,
    approval_policy_id: str | None = None,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
) -> PersistReport:
    """Persist the engine decision for one positions snapshot candidate.

    Returns ``{candidate.candidate_ref: reconciliation_decisions.id}`` when it may
    publish (the ``approval_ref`` of :func:`~.snapshots.publish_snapshot`).
    """
    bound = _bind_snapshot(result, snapshot, candidate, source_account_id)
    ctx = _context(
        owner_id=candidate.owner_id,
        account_id=candidate.account_id,
        resource=RESOURCE_POSITIONS,
        source_kind=candidate.source_kind,
        policy_epoch=candidate.policy_epoch,
        candidate_sha256=candidate.candidate_sha256,
        approval_policy_id=approval_policy_id,
        cancellation_policy_id=None,
        now=now,
    )
    return _persist(conn, result, bound, ctx=ctx, apply=apply, database=database)


def connect_reconciler(
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> Any:
    """Open a ``pdp_reconciler`` connection from ``PDP_RECONCILER_DB_*`` only.

    Refuses the live FMP schemas and the source mirror by name; never reads
    ``DB_*``/``MYSQL_*`` or ``user_settings``.
    """
    if database in REFUSED_DATABASES:
        raise PersistRefused("refused_database")
    conn = connect(database, env_prefix=ENV_PREFIX)
    autocommit = getattr(conn, "autocommit", None)
    if callable(autocommit):
        autocommit(False)
    return conn
