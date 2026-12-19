"""Owner decisions on API sync batches, through an owner-only path (#1571, #1618).

The owner reviews a staged batch (an FS-028 snapshot candidate or an FS-029
activity candidate) in Documents & Review and approves, holds or rejects it.
This module writes that decision into ``reconciliation_decisions`` as
``decided_by='owner'``; nothing else in the code base writes an owner row.

* **Owner-only path.** It runs as ``pdp_owner_reviewer``
  (``PDP_OWNER_REVIEW_DB_*``): SELECT on ``reconciliation_decisions`` and
  ``policy_epochs``, INSERT on ``reconciliation_decisions``, no UPDATE and no
  DELETE. Only an owner row carries :data:`REVIEW_COLUMN` (the hash of the
  candidate the owner reviewed). ``pdp_reconciler`` gets a column-restricted
  INSERT that excludes that column, and the ``migrate_owner_decisions``
  trigger refuses an owner row without it (and an automatic row with it), so
  the reconciler cannot write an owner decision. See
  :mod:`..migrate_owner_decisions`.
* **Immutable binding.** Each row names a content-addressed publisher ref
  (``snapshot:<candidate sha>`` or ``activity:<revision sha>``), the reviewed
  candidate hash and the policy epoch. A changed candidate has new refs, so an
  old approval never names it; a new row in a widened batch has no approval;
  a policy change (scope, consent, mapping) bumps the epoch and the publishers
  refuse an approval from an older epoch. The caller must pass the epoch the
  candidate was staged under: if it is not current, nothing is written
  (``policy_epoch_changed``).
* **Most restrictive wins.** Rows are append-only. A rejection always wins
  over an acceptance in the publishers (#1606). A hold is final for its
  candidate **unless the owner releases it for the same hash** (#1626): a
  ``release`` writes an owner ``released`` row bound to the held ref and the
  hash the hold was given to. It is refused without such a hold
  (``no_owner_hold``), for another hash (``release_hash_mismatch``) or after a
  rejection (``owner_rejection``); the ``migrate_hold_release`` trigger
  refuses the same rows (and any release that is not an owner row) in the
  database. A release frees only that hash: the publishers and an approval
  here still see a hold of any other hash (:func:`..snapshots.owner_hold_blocks`).
  An approval after an unreleased owner hold or a rejection of the same ref is
  refused instead of written (``owner_hold_or_rejection``). Holds and releases
  alternate per ref and hash: a hold after a release holds again, and each
  takes a new row id (a sequence number in :func:`owner_row_id`). An owner
  acceptance also releases an automatic hold, as the publishers already allow.
* **Deterministic and idempotent.** The row id is a UUIDv5 over owner, ref,
  reviewed hash, outcome and epoch; a resubmission resolves to ``existing``.
  All refs of one request are written in one transaction or not at all.
* **Dry run by default** (``apply=False`` rolls back); the HTTP route passes
  ``apply=True`` after the owner session and CSRF checks.

Logs and exceptions carry codes, counts and error class names only.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .._migrate import default_connect
from ..reconciliation.types import CLASS_APPROVAL, CLASS_CANCELLED, CLASS_OWNER_REJECTED
from . import snapshots as _snap

logger = logging.getLogger(__name__)

WRITER_VERSION = "portfolio-db-owner-decisions/1"
PORTFOLIO_DATABASE = _snap.PORTFOLIO_DATABASE
REFUSED_DATABASES = _snap.REFUSED_DATABASES
ENV_PREFIX = "PDP_OWNER_REVIEW_DB_"
ROLE = "pdp_owner_reviewer"
REVIEW_COLUMN = "owner_review_sha256"
DECIDED_OWNER = "owner"
ACTIONS: Mapping[str, str] = {
    "approve": "accepted",
    "hold": "deferred",
    "reject": "rejected",
    "release": "released",
}
HOLD_LABEL = "hold (final for this candidate unless the owner releases it)"
OUTCOME_HELD = _snap.OUTCOME_HELD
OUTCOME_RELEASED = _snap.OUTCOME_RELEASED
CLASS_HOLD_RELEASED = "owner_hold_released"
SOURCE_KINDS = frozenset({"snaptrade", "csv_import", "manual"})
ID_NAMESPACE = uuid.UUID("1571a0e2-0d3c-5b7e-9a1f-157115711571")
MAX_ATTEMPTS = 3
ER_DUP_ENTRY = 1062
ER_LOCK_DEADLOCK = 1213
# a racing identical decision: duplicate key, or a deadlock between two
# FOR SHARE readers that both insert; a retry resolves either to "existing"
RETRYABLE = frozenset({ER_DUP_ENTRY, ER_LOCK_DEADLOCK})
_SHA = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(r"(snapshot|activity):[0-9a-f]{64}")

# ---- SQL (named so tests can dispatch on them) ----------------------------------

SQL_DATABASE = _snap.SQL_DATABASE
SQL_ISOLATION = _snap.SQL_ISOLATION
SQL_EPOCHS = _snap.SQL_EPOCHS
_REF_SELECT = (
    "SELECT id, outcome, decided_by, policy_epoch, owner_review_sha256 "
    "FROM reconciliation_decisions WHERE owner_id = %s AND candidate_ref = %s "
    "ORDER BY id"
)
SQL_REF_ROWS = _REF_SELECT
SQL_REF_ROWS_LOCKED = _REF_SELECT + " FOR SHARE"
INSERT_COLUMNS = (
    "id",
    "owner_id",
    "candidate_ref",
    "compared_source_kind",
    "discrepancy_class",
    "outcome",
    "decided_by",
    "decided_at",
    "policy_epoch",
    REVIEW_COLUMN,
)
SQL_INSERT = (
    "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref, "
    "compared_source_kind, discrepancy_class, outcome, decided_by, decided_at, "
    "policy_epoch, owner_review_sha256) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


class OwnerDecisionRefused(ValueError):
    """Nothing was written. ``code`` is a short reason code (no values)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class OwnerDecisionFailed(RuntimeError):
    """A database error; the transaction was rolled back and a retry is safe."""


@dataclass(frozen=True)
class OwnerTarget:
    """One publisher ref the decision names; ``cancelled`` for a cancelled revision."""

    ref: str = field(repr=False)
    cancelled: bool = False


@dataclass(frozen=True)
class OwnerDecisionRequest:
    """The owner's decision on one reviewed candidate (hash and refs hidden)."""

    owner_id: str
    action: str
    reviewed_sha256: str = field(repr=False)
    source_kind: str
    candidate_epoch: int
    targets: tuple[OwnerTarget, ...] = field(repr=False)


@dataclass(frozen=True)
class OwnerDecisionReport:
    """What one call did (or, in a dry run, would do)."""

    applied: bool
    action: str
    outcome: str
    policy_epoch: int
    counts: Mapping[str, int]
    decision_ids: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class StoredDecision:
    """One ``reconciliation_decisions`` row naming a ref (no values)."""

    id: str
    outcome: str
    decided_by: str
    policy_epoch: int
    reviewed_sha256: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DecisionState:
    """Every decision naming each requested ref, plus the current epoch."""

    epoch: int | None
    rows: Mapping[str, tuple[StoredDecision, ...]] = field(repr=False)


def owner_row_id(  # pylint: disable=too-many-arguments
    owner_id: str,
    ref: str,
    reviewed_sha256: str,
    outcome: str,
    epoch: int,
    seq: int = 0,
) -> str:
    """Deterministic row id: same owner decision on the same candidate, same id.

    ``seq`` numbers the holds (and releases) of one ref and hash: the first is
    0 (the pre-#1626 id), a hold after a release is 1, and so on.
    """
    parts = [WRITER_VERSION, owner_id, ref, reviewed_sha256, outcome, str(int(epoch))]
    if seq:
        parts.append(str(int(seq)))
    return str(uuid.uuid5(ID_NAMESPACE, "|".join(parts)))


def _owner_class(action: str, target: OwnerTarget) -> str:
    if action == "reject":
        # never cancelled_at_source: the activity publisher would read a rejected
        # cancellation-class row as a source cancellation to publish
        return CLASS_OWNER_REJECTED
    if action == "approve" and target.cancelled:
        return CLASS_CANCELLED
    if action == "release":
        return CLASS_HOLD_RELEASED
    return CLASS_APPROVAL


def _validate(req: OwnerDecisionRequest) -> None:
    if not isinstance(req.owner_id, str) or not req.owner_id.strip():
        raise OwnerDecisionRefused("invalid_owner")
    if req.action not in ACTIONS:
        raise OwnerDecisionRefused("unknown_action")
    if not isinstance(req.reviewed_sha256, str) or not _SHA.fullmatch(
        req.reviewed_sha256
    ):
        raise OwnerDecisionRefused("invalid_hash")
    if req.source_kind not in SOURCE_KINDS:
        raise OwnerDecisionRefused("unsupported_source")
    if not req.targets:
        raise OwnerDecisionRefused("no_targets")
    refs = [t.ref for t in req.targets]
    if not all(isinstance(r, str) and _REF.fullmatch(r) for r in refs):
        raise OwnerDecisionRefused("invalid_ref")
    if len(set(refs)) != len(refs):
        raise OwnerDecisionRefused("duplicate_ref")
    if isinstance(req.candidate_epoch, bool) or not isinstance(
        req.candidate_epoch, int
    ):
        raise OwnerDecisionRefused("invalid_epoch")


def _check_database(cur: Any, database: str) -> None:
    if database in REFUSED_DATABASES:
        raise OwnerDecisionRefused("refused_database")
    cur.execute(SQL_DATABASE)
    row = cur.fetchone()
    if not row or row[0] != database:
        raise OwnerDecisionRefused("database_mismatch")


def _current_epoch(cur: Any, owner_id: str) -> int | None:
    cur.execute(SQL_EPOCHS, (owner_id,))
    epochs = [int(r[0]) for r in cur.fetchall()]
    return max(epochs) if epochs else None


def _rows(cur: Any, sql: str, owner_id: str, ref: str) -> tuple[StoredDecision, ...]:
    cur.execute(sql, (owner_id, ref))
    return tuple(
        StoredDecision(str(r[0]), str(r[1]), str(r[2]), int(r[3]), r[4])
        for r in cur.fetchall()
    )


def _hold_counts(owner: list[StoredDecision], sha: str) -> tuple[list[str], int]:
    holds = sorted(
        d.id for d in owner if d.outcome == OUTCOME_HELD and d.reviewed_sha256 == sha
    )
    releases = sum(
        1 for d in owner if d.outcome == OUTCOME_RELEASED and d.reviewed_sha256 == sha
    )
    return holds, releases


def _plan_target(
    owner: list[StoredDecision], outcome: str, sha: str
) -> tuple[str | None, int]:
    """(existing row id or ``None``, sequence number) for one ref; may refuse.

    Holds and releases of one ref and hash alternate (#1626): a hold while
    held, or a release while released, resolves to an existing row instead of
    writing another one.
    """
    triples = [(d.outcome, d.decided_by, d.reviewed_sha256) for d in owner]
    rejected = any(d.outcome == "rejected" for d in owner)
    holds, releases = _hold_counts(owner, sha)
    if outcome == "accepted":
        if rejected or _snap.owner_hold_blocks(triples, sha):
            # a hold is final for this candidate unless released for this hash
            raise OwnerDecisionRefused("owner_hold_or_rejection")
        return None, 0
    if outcome == OUTCOME_RELEASED:
        if rejected:
            raise OwnerDecisionRefused("owner_rejection")
        if not holds:
            held = any(d.outcome == OUTCOME_HELD for d in owner)
            raise OwnerDecisionRefused(
                "release_hash_mismatch" if held else "no_owner_hold"
            )
        if releases >= len(holds):
            mine = sorted(
                d.id
                for d in owner
                if d.outcome == OUTCOME_RELEASED and d.reviewed_sha256 == sha
            )
            return mine[-1], 0
        return None, releases
    if outcome == OUTCOME_HELD:
        if len(holds) > releases:
            return holds[-1], 0
        return None, len(holds)
    return None, 0


def _rollback(conn: Any) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        logger.info("owner decisions: rollback failed")


def _txn(
    conn: Any, cur: Any, req: OwnerDecisionRequest, now: datetime
) -> tuple[int, dict[str, str], dict[str, int]]:
    cur.execute(SQL_ISOLATION)
    conn.begin()
    epoch = _current_epoch(cur, req.owner_id)
    if epoch is None:
        raise OwnerDecisionRefused("no_policy_epoch")
    if epoch != req.candidate_epoch:
        raise OwnerDecisionRefused("policy_epoch_changed")
    outcome = ACTIONS[req.action]
    ids: dict[str, str] = {}
    counts = {"inserted": 0, "existing": 0}
    planned: list[tuple] = []
    for t in req.targets:
        existing = _rows(cur, SQL_REF_ROWS_LOCKED, req.owner_id, t.ref)
        owner = [d for d in existing if d.decided_by == DECIDED_OWNER]
        found, seq = _plan_target(owner, outcome, req.reviewed_sha256)
        if found is not None:
            ids[t.ref] = found
            counts["existing"] += 1
            continue
        rid = owner_row_id(
            req.owner_id, t.ref, req.reviewed_sha256, outcome, epoch, seq
        )
        ids[t.ref] = rid
        if any(d.id == rid for d in existing):
            counts["existing"] += 1
            continue
        planned.append(
            (
                rid,
                req.owner_id,
                t.ref,
                req.source_kind,
                _owner_class(req.action, t),
                outcome,
                DECIDED_OWNER,
                now,
                epoch,
                req.reviewed_sha256,
            )
        )
    for params in planned:
        try:
            cur.execute(SQL_INSERT, params)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if _code(exc) in RETRYABLE:
                raise _Race() from exc
            raise
        counts["inserted"] += 1
    return epoch, ids, counts


class _Race(Exception):
    """A concurrent identical decision committed first; retry resolves it."""


def _code(exc: BaseException) -> int | None:
    args = getattr(exc, "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def record_owner_decision(
    conn: Any,
    request: OwnerDecisionRequest,
    *,
    database: str = PORTFOLIO_DATABASE,
    apply: bool = False,
    now: datetime | None = None,
) -> OwnerDecisionReport:
    """Write the owner's decision on every ref of one reviewed candidate.

    Raises :class:`OwnerDecisionRefused` (nothing written) or
    :class:`OwnerDecisionFailed` (rolled back). ``conn`` must be a
    ``pdp_owner_reviewer`` connection (:func:`connect_owner_reviewer`).
    """
    _validate(request)
    if database in REFUSED_DATABASES:
        raise OwnerDecisionRefused("refused_database")
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = stamp.replace(tzinfo=None)
    cur = conn.cursor()
    _check_database(cur, database)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            epoch, ids, counts = _txn(conn, cur, request, stamp)
        except _Race:
            _rollback(conn)
            if attempt == MAX_ATTEMPTS:
                raise OwnerDecisionFailed("race") from None
            continue
        except OwnerDecisionRefused as exc:
            _rollback(conn)
            logger.info("owner decision refused: %s", exc.code)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            _rollback(conn)
            logger.warning("owner decision failed: %s", type(exc).__name__)
            raise OwnerDecisionFailed(type(exc).__name__) from None
        if apply:
            conn.commit()
        else:
            _rollback(conn)
        logger.info(
            "owner decision %s: refs=%d inserted=%d existing=%d applied=%s",
            request.action,
            len(ids),
            counts["inserted"],
            counts["existing"],
            apply,
        )
        return OwnerDecisionReport(
            apply, request.action, ACTIONS[request.action], epoch, counts, ids
        )
    raise OwnerDecisionFailed("race")  # pragma: no cover - loop always returns


def read_decision_state(
    conn: Any,
    owner_id: str,
    refs: Iterable[str],
    *,
    database: str = PORTFOLIO_DATABASE,
) -> DecisionState:
    """Read every decision naming ``refs`` and the current epoch (no writes)."""
    cur = conn.cursor()
    _check_database(cur, database)
    try:
        epoch = _current_epoch(cur, owner_id)
        rows = {ref: _rows(cur, SQL_REF_ROWS, owner_id, ref) for ref in refs}
    finally:
        _rollback(conn)
    return DecisionState(epoch, rows)


def connect_owner_reviewer(
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> Any:
    """Open a ``pdp_owner_reviewer`` connection from ``PDP_OWNER_REVIEW_DB_*`` only.

    Never reads ``DB_*``/``MYSQL_*``, the reconciler's or the publisher's
    settings; refuses the live FMP schemas and the source mirror by name.
    """
    if database in REFUSED_DATABASES:
        raise OwnerDecisionRefused("refused_database")
    conn = connect(database, env_prefix=ENV_PREFIX)
    autocommit = getattr(conn, "autocommit", None)
    if callable(autocommit):
        autocommit(False)
    return conn


class MySqlOwnerDecisionStore:
    """The owner review's decision store: one reviewer connection per call."""

    def __init__(
        self,
        connect: Callable[[], Any] = connect_owner_reviewer,
        database: str = PORTFOLIO_DATABASE,
    ) -> None:
        self._connect = connect
        self._database = database

    def state(self, owner_id: str, refs: Iterable[str]) -> DecisionState:
        """Decisions naming ``refs`` (read only)."""
        conn = self._connect()
        try:
            return read_decision_state(conn, owner_id, refs, database=self._database)
        finally:
            conn.close()

    def record(self, request: OwnerDecisionRequest) -> OwnerDecisionReport:
        """Write and commit the owner's decision."""
        conn = self._connect()
        try:
            return record_owner_decision(
                conn, request, database=self._database, apply=True
            )
        finally:
            conn.close()
