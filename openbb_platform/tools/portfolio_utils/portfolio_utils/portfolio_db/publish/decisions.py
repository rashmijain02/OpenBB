"""Persist FS-027 reconciliation decisions keyed by publisher ``revision_ref`` (#1606).

The FS-027 engine (``reconciliation.engine``) decides per evidence id
(``fact_key#rN``) or snapshot id; the publishers (#1569, #1570) accept a
``reconciliation_decisions`` row only when its ``candidate_ref`` is *their*
``revision_ref`` (``activity:<sha>`` / ``snapshot:<sha>``). This module joins the
two: the caller binds each engine candidate it intends to publish to the
publisher's ref (:class:`DecisionBinding`) and :func:`persist_decisions` writes
the engine's decision under that ref, then returns the approval map the
publishers take.

* **Role** ``pdp_reconciler`` (``PDP_RECONCILER_DB_*``): SELECT, INSERT on
  ``reconciliation_decisions``; SELECT on ``approval_policies`` and
  ``policy_epochs``. No UPDATE and no DELETE, so a persisted row (held,
  rejected or owner) can never be rewritten by a later engine run. Grants are
  emitted by ``migrate_publication`` / ``migrate_compat`` ``--emit-grants``.
* **Dry run by default.** Without ``apply=True`` the plan runs inside a
  transaction that is rolled back: nothing is written.
* **Deterministic and idempotent.** The row id is a UUIDv5 over owner,
  ``revision_ref``, the engine's content-addressed ``decision_id``, the policy
  epoch, the approval policy and the source kind. A re-run finds the row and
  writes nothing; a racing duplicate (1062) retries and resolves to ``existing``.
* **Owner decisions win.** If any ``decided_by='owner'`` row names the ref, the
  persister writes nothing: an owner rejection or hold is kept and never
  approved; an owner acceptance at the current epoch is returned as the
  approval. The persister only writes ``auto_policy`` rows and never forges an
  owner row (an engine decision that reflects an owner input is reported
  ``owner_pending`` until the owner control plane records it under this ref).
* **Holds stick.** An engine acceptance is not written for a ref that already
  has a non-accepted ``auto_policy`` row (held or rejected); only an owner
  decision releases it.
* **Only publishable acceptances.** An accepted decision is approved only when it
  backs an effective canonical fact (``result.facts``); an acceptance that merely
  attaches evidence to another fact is not written (``not_publishable``). A
  source cancellation (``rejected`` + ``cancelled_at_source``) is written and
  returned, since the activity publisher accepts it for a cancelled revision only.
* **Policy epoch** is re-read with ``FOR SHARE`` inside the transaction, must
  equal the caller's epoch and is recorded on every row. ``auto_policy`` rows need
  a current ``auto_within_tolerance`` approval policy of the same owner, resource
  and account (the migration's trigger enforces the mode too).

Logs and exceptions carry codes and counts only, never values, evidence ids or
account identifiers.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .._migrate import default_connect
from ..reconciliation.types import (
    CLASS_CANCELLED,
    DECIDED_AUTO,
    DECIDED_OWNER,
    OUTCOME_ACCEPTED,
    OUTCOME_NEEDS_REVIEW,
    OUTCOME_REJECTED,
    Decision,
    ReconciliationResult,
    sha256_json,
)
from . import snapshots as _snap

logger = logging.getLogger(__name__)

PERSISTER_VERSION = "portfolio-db-decision-persister/1"
PORTFOLIO_DATABASE = _snap.PORTFOLIO_DATABASE
REFUSED_DATABASES = _snap.REFUSED_DATABASES
ENV_PREFIX = "PDP_RECONCILER_DB_"
AUTO_MODE = "auto_within_tolerance"
# fixed namespace so ids are stable across hosts and runs
ID_NAMESPACE = uuid.UUID("6f1c5e0a-1606-5a7e-9d1c-0c4a5e1f1606")

REF_PREFIX = {"activities": "activity", "positions": "snapshot", "balances": "snapshot"}
SOURCE_KINDS = ("snaptrade", "csv_import", "csv_legacy", "manual")
_REF = re.compile(r"^(activity|snapshot):[0-9a-f]{64}$")
_DB_OUTCOME = {
    OUTCOME_ACCEPTED: "accepted",
    OUTCOME_NEEDS_REVIEW: "deferred",
    OUTCOME_REJECTED: "rejected",
}

# statuses (per revision_ref)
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
    "SELECT id, outcome, decided_by, policy_epoch, discrepancy_class "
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
class DecisionBinding:
    """Engine ``candidate_ref`` -> the publisher's ``revision_ref``."""

    candidate_ref: str = field(repr=False)
    revision_ref: str


@dataclass(frozen=True)
class PersistReport:
    """What one call did (or, in a dry run, would do). Refs are hashes only."""

    applied: bool
    approvals: Mapping[str, str]
    statuses: Mapping[str, str]
    counts: Mapping[str, int]


@dataclass(frozen=True)
class _Plan:
    revision_ref: str
    status: str
    action: str
    row_id: str | None
    params: tuple | None = None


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


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---- validation (pure) ------------------------------------------------------------


def _validate(  # pylint: disable=too-many-arguments
    result: ReconciliationResult,
    bindings: Any,
    *,
    owner_id: str,
    account_id: str,
    resource: str,
    source_kind: str,
    policy_epoch: Any,
    approval_policy_id: str | None,
) -> list[tuple[DecisionBinding, Decision]]:
    _snap._check_id(owner_id)  # pylint: disable=protected-access
    _snap._check_id(account_id)  # pylint: disable=protected-access
    if approval_policy_id is not None:
        _snap._check_id(approval_policy_id)  # pylint: disable=protected-access
    if resource not in REF_PREFIX:
        raise PersistRefused("unsupported_resource")
    if source_kind not in SOURCE_KINDS:
        raise PersistRefused("unsupported_source_kind")
    if (
        isinstance(policy_epoch, bool)
        or not isinstance(policy_epoch, int)
        or policy_epoch < 0
    ):
        raise PersistRefused("invalid_epoch")
    if not isinstance(bindings, tuple) or not bindings:
        raise PersistRefused("empty_bindings")
    by_ref: dict[str, list[Decision]] = {}
    for d in result.decisions:
        by_ref.setdefault(d.candidate_ref, []).append(d)
    seen_c: set[str] = set()
    seen_r: set[str] = set()
    out = []
    for b in bindings:
        if not isinstance(b, DecisionBinding) or not isinstance(b.revision_ref, str):
            raise PersistRefused("invalid_binding")
        m = _REF.fullmatch(b.revision_ref)
        if m is None or m.group(1) != REF_PREFIX[resource]:
            raise PersistRefused("invalid_ref")
        if b.candidate_ref in seen_c or b.revision_ref in seen_r:
            raise PersistRefused("duplicate_binding")
        seen_c.add(b.candidate_ref)
        seen_r.add(b.revision_ref)
        found = [d for d in by_ref.get(b.candidate_ref, ()) if d.resource == resource]
        if not found:
            raise PersistRefused("decision_missing")
        if len(found) > 1:
            raise PersistRefused("decision_ambiguous")
        out.append((b, found[0]))
    return sorted(out, key=lambda p: p[0].revision_ref)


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
    owner_id: str,
    policy_id: str | None,
    resource: str,
    account_id: str,
    now: datetime,
) -> None:
    if policy_id is None:
        raise PersistRefused("approval_policy_missing")
    cur.execute(SQL_POLICY, (owner_id, policy_id))
    row = cur.fetchone()
    if row is None:
        raise PersistRefused("approval_policy_invalid")
    mode, p_resource, p_account, start, end = row
    at = _naive(now)
    if (
        mode != AUTO_MODE
        or p_resource != resource
        or p_account not in (None, account_id)
        or _naive(start) > at
        or (end is not None and _naive(end) <= at)
    ):
        raise PersistRefused("approval_policy_invalid")


def _publishable_status(d: Decision, fact_decisions: set[str]) -> str:
    if d.outcome == OUTCOME_ACCEPTED:
        return ST_APPROVED if d.decision_id in fact_decisions else ST_NOT_PUBLISHABLE
    if d.outcome == OUTCOME_REJECTED and d.discrepancy_class == CLASS_CANCELLED:
        return ST_CANCELLATION
    return ST_HELD if d.outcome == OUTCOME_NEEDS_REVIEW else ST_REJECTED


def _plan_owner(ref: str, owner_rows: list[tuple], epoch: int) -> _Plan:
    outcomes = {r[1] for r in owner_rows}
    if "rejected" in outcomes:
        return _Plan(ref, ST_OWNER_REJECTED, "skipped", None)
    accepted = sorted(
        r[0] for r in owner_rows if r[1] == "accepted" and int(r[3]) == epoch
    )
    if accepted and "deferred" not in outcomes:
        return _Plan(ref, ST_OWNER_ACCEPTED, "skipped", accepted[0])
    return _Plan(ref, ST_OWNER_PENDING, "skipped", None)


def _plan_one(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    cur: Any,
    b: DecisionBinding,
    d: Decision,
    ctx: dict[str, Any],
    fact_decisions: set[str],
) -> _Plan:
    ref = b.revision_ref
    cur.execute(SQL_EXISTING, (ctx["owner_id"], ref))
    existing = [tuple(r) for r in cur.fetchall()]
    owner_rows = [r for r in existing if r[2] == DECIDED_OWNER]
    if owner_rows:
        return _plan_owner(ref, owner_rows, ctx["epoch"])
    if d.decided_by != DECIDED_AUTO:
        return _Plan(ref, ST_OWNER_PENDING, "skipped", None)  # never forge owner rows
    status = _publishable_status(d, fact_decisions)
    if status == ST_NOT_PUBLISHABLE:
        return _Plan(ref, status, "skipped", None)
    row_id = decision_row_id(
        ctx["owner_id"],
        ref,
        d,
        ctx["epoch"],
        ctx["policy_id"],
        ctx["source_kind"],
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
        return _Plan(ref, status, "existing", row_id)
    if outcome == "accepted" and any(r[1] != "accepted" for r in existing):
        return _Plan(ref, ST_HELD, "skipped", None)  # a hold is released by the owner
    params = (
        row_id,
        ctx["owner_id"],
        ref,
        ctx["source_kind"],
        json.dumps(dict(d.tolerance), sort_keys=True) if d.tolerance else None,
        d.discrepancy_class,
        outcome,
        DECIDED_AUTO,
        ctx["policy_id"],
        ctx["decided_at"],
        ctx["epoch"],
    )
    return _Plan(ref, status, "inserted", row_id, params)


def _run_txn(
    conn: Any,
    cur: Any,
    pairs: list[tuple[DecisionBinding, Decision]],
    ctx: dict[str, Any],
    fact_decisions: set[str],
) -> list[_Plan]:
    cur.execute(SQL_ISOLATION)
    conn.begin()
    epoch = _current_epoch(cur, ctx["owner_id"])
    if epoch != ctx["epoch"]:
        raise PersistRefused("policy_epoch_changed")
    plans = [_plan_one(cur, b, d, ctx, fact_decisions) for b, d in pairs]
    # re-checked for reused rows too: an ended policy approves nothing
    if any(p.action in ("inserted", "existing") for p in plans):
        _check_policy(
            cur,
            ctx["owner_id"],
            ctx["policy_id"],
            ctx["resource"],
            ctx["account_id"],
            ctx["now"],
        )
    for p in plans:
        if p.params is not None:
            cur.execute(SQL_INSERT, p.params)
    return plans


def _report(applied: bool, plans: Iterable[_Plan]) -> PersistReport:
    plans = list(plans)
    counts = {k: 0 for k in (*ACTIONS, *STATUSES)}
    approvals: dict[str, str] = {}
    statuses: dict[str, str] = {}
    for p in plans:
        counts[p.action] += 1
        counts[p.status] += 1
        statuses[p.revision_ref] = p.status
        if p.row_id and p.status in (ST_APPROVED, ST_CANCELLATION, ST_OWNER_ACCEPTED):
            approvals[p.revision_ref] = p.row_id
    return PersistReport(applied, approvals, statuses, counts)


def persist_decisions(  # pylint: disable=too-many-arguments,too-many-locals
    conn: Any,
    result: ReconciliationResult,
    bindings: tuple[DecisionBinding, ...],
    *,
    owner_id: str,
    account_id: str,
    resource: str,
    source_kind: str,
    policy_epoch: int,
    approval_policy_id: str | None = None,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
) -> PersistReport:
    """Write the engine's decisions under the publishers' refs (see module doc).

    ``conn`` is a DB-API connection for ``pdp_reconciler``
    (:func:`connect_reconciler`). Dry run unless ``apply=True``. Returns the
    approval map ``revision_ref -> reconciliation_decisions.id`` for the refs that
    may publish. Raises :class:`PersistRefused` (nothing written) or
    :class:`PersistFailed` (rolled back; retry is safe).
    """
    pairs = _validate(
        result,
        bindings,
        owner_id=owner_id,
        account_id=account_id,
        resource=resource,
        source_kind=source_kind,
        policy_epoch=policy_epoch,
        approval_policy_id=approval_policy_id,
    )
    at = now()
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise PersistRefused("naive_timestamp")
    ctx = {
        "owner_id": owner_id,
        "account_id": account_id,
        "resource": resource,
        "source_kind": source_kind,
        "epoch": policy_epoch,
        "policy_id": approval_policy_id,
        "now": at,
        "decided_at": _naive(at),
    }
    fact_decisions = {f.decision_id for f in result.facts}
    cur = conn.cursor()
    _check_session(cur, database)
    for attempt in range(MAX_ATTEMPTS):
        try:
            plans = _run_txn(conn, cur, pairs, ctx, fact_decisions)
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
            if code is not None or isinstance(
                exc, _snap._db_error_types()
            ):  # pylint: disable=protected-access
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
