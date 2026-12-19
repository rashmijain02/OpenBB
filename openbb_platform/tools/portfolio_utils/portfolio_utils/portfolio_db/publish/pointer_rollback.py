"""Owner-approved rollback of an effective generation pointer (#1640, PRD 21 step 3).

PRD 21 rollback step 3: revert an account/resource's effective source pointer
to a prior approved generation, only through a recorded owner decision. This
module moves ``canonical_generations.effective_marker`` of ONE account and ONE
resource (``positions`` or ``balances``) from the current effective generation
to a chosen **earlier accepted** generation, and records the move as an
append-only ``pointer_rollback_decisions`` row, in one InnoDB transaction.

* **Never deletes or edits facts.** Snapshots, rows, receipts, lineage and
  decisions are untouched. Only the two pointer columns move: the current
  generation gets ``effective_marker = NULL, superseded_at = now`` and the
  target ``effective_marker = 1, superseded_at = NULL`` (its previous
  ``superseded_at`` is kept in the decision row). The chain's in-force history
  is recorded in ``canonical_generation_intervals`` in the same transaction
  (#1643): the current generation's open interval is closed at the decision
  instant and the target's opened there. As-known-at reads of the read API use
  those intervals, so any sequence of rollbacks keeps the history exact (the
  earlier ``history_conflict`` refusal is no longer needed and was removed).
* **Refusals (codes, nothing written):** ``unsupported_resource`` (activities
  have per-activity revision pointers, not a snapshot generation; out of
  scope), ``no_effective_generation``, ``stale_pointer`` (the caller's
  ``expected_current_generation_id`` is not the effective one: optimistic
  check), ``target_not_found`` (unknown, or another owner's),
  ``target_other_account`` / ``target_other_resource``, ``target_is_current``,
  ``target_not_earlier``, ``target_erased`` (its receipt is ``erased``),
  ``target_not_accepted`` (receipt not ``committed``, approval missing or not
  ``accepted``, or a later hold or rejection of the same candidate),
  for a SnapTrade target the erasure fence of
  the publishers (``restore_fence_closed``, ``connector_erased``, ledger
  codes): erased data is never resurrected, and ``connector_fence_open`` (PRD
  21 steps 1-2: the generation rolled away from, or a newer one, is SnapTrade
  and the connector is neither paused nor disconnected while the account's
  SnapTrade link is still included).
* **Locking**: the chain head ``FOR UPDATE`` (the publishers' own lock, so a
  publish of the same account/resource waits), then the effective and the
  target rows ``FOR UPDATE``; acceptance, erasure and connector-fence reads are
  ``FOR SHARE`` like the publishers'. ``REPEATABLE READ``.
* **Resume semantics.** The rollback does not pause anything (it requires the
  connector to be stopped first, see ``connector_fence_open``). A later publish
  of this account/resource still passes every publisher fence (a paused,
  disconnected or erased SnapTrade connector, a closed or excluded source link,
  an ended auto-publish policy and a stale policy epoch all refuse it). A
  publish that passes them supersedes the rolled-back pointer normally when it
  is newer than the generation now in force. To keep the rollback in place
  after resuming, the owner excludes the account's SnapTrade link (or keeps
  the connector paused, or revokes the auto-publish policy).
* Runs as ``pdp_pointer_rollback`` (``PDP_POINTER_ROLLBACK_DB_*``), see
  :mod:`..migrate_pointer_rollback`. Dry run by default (``apply=False`` runs
  every check, then rolls back). Callers: the import wizard's owner route
  (owner session + CSRF + bearer token, channel ``owner_session``) and this
  module's CLI (channel ``operator_cli``). MCP profiles cannot reach the route.
  Also SELECT/INSERT and column UPDATE ``(in_force_to)`` on the intervals
  (``migrate_generation_intervals``).
* **Operator CLI (#1696).** Bound to the owner like ``connector_cli`` (#1646):
  ``--owner`` must equal ``IMPORT_WIZARD_OWNER_ID`` or the CLI refuses before
  any connection. The reason comes from ``--reason-file`` and only
  ``sha256:<hex>`` of its normalised text is stored in the decision's
  ``reason`` column; the text never reaches the row, the output or the logs
  (an unsalted hash can still confirm a guessed reason). The removed inline
  ``--reason`` is refused (``reason_flag_removed``) before parsing, so its
  text is never echoed by an argparse error (#1714). Any other argparse error
  (a mistyped flag, a bad choice) prints only ``{"refused":
  "arguments_invalid"}`` (#1740). The reason file must hold one line, as the
  owner route requires (#1740). The owner route stores the same
  ``sha256:<hex>`` for the same reason.

Logs and exceptions carry codes, ids and counts only, never values or reasons.
"""

# CLI: prints are its output (ids, numbers and codes; never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .. import intervals as _intervals
from .._migrate import default_connect
from ..operator_auth import (
    OWNER_ID_ENV,
    QuietArgumentParser,
    Refused,
    check_owner,
    reason_digest,
)
from . import snapshots as _snap

logger = logging.getLogger(__name__)

WRITER_VERSION = "portfolio-db-pointer-rollback/1"
PORTFOLIO_DATABASE = _snap.PORTFOLIO_DATABASE
REFUSED_DATABASES = _snap.REFUSED_DATABASES
ENV_PREFIX = "PDP_POINTER_ROLLBACK_DB_"
ROLE = "pdp_pointer_rollback"
RESOURCES = ("positions", "balances")
CHANNELS = ("owner_session", "operator_cli")
REASON_MAX = 500
MAX_ATTEMPTS = 3
FENCED = tuple(_snap.FENCED_SOURCES)

# ---- SQL (named so tests can dispatch on them) ----------------------------------

SQL_DATABASE = _snap.SQL_DATABASE
SQL_ISOLATION = _snap.SQL_ISOLATION
SQL_LOCK_CHAIN = _snap.SQL_LOCK_CHAIN
SQL_LOCK_EFFECTIVE = (
    "SELECT id, generation_no FROM canonical_generations WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s AND effective_marker = 1 FOR UPDATE"
)
SQL_LOCK_TARGET = (
    "SELECT id, account_id, resource, generation_no, receipt_id, superseded_at "
    "FROM canonical_generations WHERE owner_id = %s AND id = %s FOR UPDATE"
)
# Acceptance reads are locking reads FOR SHARE, as in the publisher (#1606): a
# hold or rejection committed concurrently is waited for and seen, never missed.
SQL_TARGET_RECEIPT = (
    "SELECT source_kind, status, approval_ref FROM ingest_receipts "
    "WHERE owner_id = %s AND id = %s FOR SHARE"
)
SQL_APPROVAL = (
    "SELECT outcome, candidate_ref FROM reconciliation_decisions "
    "WHERE owner_id = %s AND id = %s FOR SHARE"
)
SQL_REF_DECISIONS = (
    "SELECT id, outcome, decided_by, discrepancy_class FROM reconciliation_decisions "
    "WHERE owner_id = %s AND candidate_ref = %s ORDER BY id FOR SHARE"
)
# PRD 21 steps 1-2: source kinds of the generation being rolled away from and of
# every newer generation of the chain (the head lock keeps the chain still).
SQL_NEWER_SOURCES = (
    "SELECT DISTINCT r.source_kind FROM canonical_generations g "
    "JOIN ingest_receipts r ON r.owner_id = g.owner_id AND r.id = g.receipt_id "
    "WHERE g.owner_id = %s AND g.account_id = %s AND g.resource = %s "
    "AND g.generation_no >= %s"
)
SQL_UNSET_CURRENT = (
    "UPDATE canonical_generations SET effective_marker = NULL, superseded_at = %s "
    "WHERE owner_id = %s AND id = %s AND effective_marker = 1"
)
SQL_SET_TARGET = (
    "UPDATE canonical_generations SET effective_marker = 1, superseded_at = NULL "
    "WHERE owner_id = %s AND id = %s AND effective_marker IS NULL"
)
INSERT_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "resource",
    "from_generation_id",
    "from_generation_no",
    "to_generation_id",
    "to_generation_no",
    "to_source_kind",
    "to_prior_superseded_at",
    "decided_by",
    "channel",
    "reason",
    "decision_sha256",
    "decided_at",
)
SQL_INSERT_DECISION = (
    "INSERT INTO pointer_rollback_decisions ("  # noqa: S608
    + ", ".join(INSERT_COLUMNS)
    + ") VALUES ("
    + ", ".join(["%s"] * len(INSERT_COLUMNS))
    + ")"
)
# The owner's view of one chain (ids, numbers, dates, kinds, counts; no amounts).
SQL_LIST_CHAIN = (
    "SELECT g.id, g.generation_no, g.effective_marker, g.valid_as_of, "
    "g.published_at, g.superseded_at, r.source_kind, r.status, "
    "s.completeness, s.row_count, r.approval_ref IS NOT NULL "
    "FROM canonical_generations g "
    "JOIN ingest_receipts r ON r.owner_id = g.owner_id AND r.id = g.receipt_id "
    "LEFT JOIN account_snapshots s ON s.owner_id = g.owner_id "
    "AND s.id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.account_id = %s AND g.resource = %s "
    "ORDER BY g.generation_no DESC LIMIT 200"
)
SQL_LIST_DECISIONS = (
    "SELECT id, from_generation_no, to_generation_no, to_source_kind, channel, "
    "decided_at FROM pointer_rollback_decisions WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s ORDER BY decided_at DESC, id LIMIT 50"
)
# The owner's rollback account picker (#1716): ids and masked labels only, of
# accounts that have a positions or balances chain.
SQL_LIST_ACCOUNTS = (
    "SELECT a.id, a.masked_label FROM accounts a "
    "WHERE a.owner_id = %s AND EXISTS (SELECT 1 FROM canonical_generations g "
    "WHERE g.owner_id = a.owner_id AND g.account_id = a.id "
    "AND g.resource IN ('positions', 'balances')) "
    "ORDER BY a.masked_label, a.id LIMIT 200"
)


class RollbackRefused(ValueError):
    """Nothing was written. ``code`` is a short reason code (no values)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RollbackFailed(RuntimeError):
    """A database error; the transaction was rolled back and a retry is safe."""


@dataclass(frozen=True)
class RollbackRequest:
    """One owner request: move ``account_id``/``resource`` to ``to_generation_id``."""

    owner_id: str
    account_id: str
    resource: str
    to_generation_id: str
    expected_current_generation_id: str
    reason: str
    channel: str = "owner_session"


@dataclass(frozen=True)
class RollbackResult:
    """Ids, numbers and the decision hash (no values, no reason)."""

    applied: bool
    decision_id: str
    decision_sha256: str
    from_generation_id: str
    from_generation_no: int
    to_generation_id: str
    to_generation_no: int
    to_source_kind: str

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form."""
        return {
            "applied": self.applied,
            "decision_id": self.decision_id,
            "decision_sha256": self.decision_sha256,
            "from_generation_id": self.from_generation_id,
            "from_generation_no": self.from_generation_no,
            "to_generation_id": self.to_generation_id,
            "to_generation_no": self.to_generation_no,
            "to_source_kind": self.to_source_kind,
        }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_id(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def validate(req: RollbackRequest) -> None:
    """Refuse a malformed request before any SQL."""
    if req.resource == "activities":
        raise RollbackRefused("unsupported_resource")
    if req.resource not in RESOURCES:
        raise RollbackRefused("unsupported_resource")
    for value in (
        req.owner_id,
        req.account_id,
        req.to_generation_id,
        req.expected_current_generation_id,
    ):
        if not _is_id(value):
            raise RollbackRefused("invalid_id")
    if req.channel not in CHANNELS:
        raise RollbackRefused("invalid_channel")
    reason = req.reason if isinstance(req.reason, str) else ""
    if not reason.strip():
        raise RollbackRefused("reason_required")
    if len(reason) > REASON_MAX:
        raise RollbackRefused("reason_too_long")
    if any(ord(ch) < 32 and ch not in "\t" for ch in reason):
        raise RollbackRefused("reason_invalid")
    if req.to_generation_id == req.expected_current_generation_id:
        raise RollbackRefused("target_is_current")


def decision_sha256(req: RollbackRequest, facts: dict[str, Any]) -> str:
    """SHA-256 over the request, the moved generations and the decision time."""
    body = {
        "v": WRITER_VERSION,
        "owner": req.owner_id,
        "account": req.account_id,
        "resource": req.resource,
        "channel": req.channel,
        "reason": req.reason,
        **facts,
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _db_ts(value: datetime) -> datetime:
    return _snap._db_ts(value)  # pylint: disable=protected-access


def _check_accepted(cur: Any, owner: str, receipt: tuple) -> None:
    _source_kind, status, approval_ref = receipt
    if status == "erased":
        raise RollbackRefused("target_erased")
    if status != "committed":
        raise RollbackRefused("target_not_accepted")
    if approval_ref is None:
        # Only csv_legacy generations (#1625) have no approval: the legacy
        # generations step publishes them with approval_ref NULL because legacy
        # data is never reconciled or accepted (legacy_unverified). They are
        # never a rollback target (list_chain never suggests one); any other
        # generation without an approval is not accepted either: fail closed.
        raise RollbackRefused("target_not_accepted")
    cur.execute(SQL_APPROVAL, (owner, approval_ref))
    row = cur.fetchone()
    if row is None or row[0] != "accepted":
        raise RollbackRefused("target_not_accepted")
    cur.execute(SQL_REF_DECISIONS, (owner, row[1]))
    if _snap.blocking_decisions(cur.fetchall(), approval_ref):
        raise RollbackRefused("target_not_accepted")


def _check_connector_fence(cur: Any, req: RollbackRequest, current_no: int) -> None:
    """PRD 21 steps 1-2 before step 3 (``connector_fence_open``).

    When the generation being rolled away from, or any newer one of the chain,
    came from a fenced connector (SnapTrade), that connector must already be
    stopped for this account: the owner's binding is ``paused`` or
    ``disconnected``, or the account has no open ``included`` link of that
    source (the owner excluded it). Otherwise the next connector publish would
    simply supersede the rollback. The same FOR SHARE reads as the publishers,
    so a concurrent resume or re-include waits for this transaction.
    """
    cur.execute(
        SQL_NEWER_SOURCES, (req.owner_id, req.account_id, req.resource, current_no)
    )
    kinds = {str(r[0]) for r in cur.fetchall()}
    for provider in sorted({_snap.FENCED_SOURCES[k] for k in kinds if k in FENCED}):
        cur.execute(_snap.SQL_CONNECTOR_STATES, (req.owner_id, provider))
        states = {str(r[0]) for r in cur.fetchall()}
        if states & {"paused", "disconnected"}:
            continue
        cur.execute(_snap.SQL_SOURCE_LINK_KINDS, (req.owner_id, req.account_id))
        linked = {str(r[0]) for r in cur.fetchall()}
        if any(_snap.FENCED_SOURCES.get(k) == provider for k in linked):
            raise RollbackRefused("connector_fence_open")


def _rollback_txn(  # pylint: disable=too-many-locals
    conn: Any,
    cur: Any,
    req: RollbackRequest,
    apply: bool,
    now: Callable[[], datetime],
) -> RollbackResult:
    owner = req.owner_id
    # 1. serialize with the publishers on the chain head, then lock both rows
    cur.execute(SQL_LOCK_CHAIN, (owner, req.account_id, req.resource))
    if cur.fetchone() is None:
        raise RollbackRefused("no_effective_generation")
    cur.execute(SQL_LOCK_EFFECTIVE, (owner, req.account_id, req.resource))
    current = cur.fetchone()
    if current is None:
        raise RollbackRefused("no_effective_generation")
    if current[0] != req.expected_current_generation_id:
        raise RollbackRefused("stale_pointer")
    cur.execute(SQL_LOCK_TARGET, (owner, req.to_generation_id))
    target = cur.fetchone()
    if target is None:
        raise RollbackRefused("target_not_found")
    tid, account, resource, tno, receipt_id, prior_superseded = target
    if account != req.account_id:
        raise RollbackRefused("target_other_account")
    if resource != req.resource:
        raise RollbackRefused("target_other_resource")
    if tid == current[0]:
        raise RollbackRefused("target_is_current")
    if int(tno) >= int(current[1]):
        raise RollbackRefused("target_not_earlier")
    # 2. the target must be accepted, not erased, and not behind a fence
    cur.execute(SQL_TARGET_RECEIPT, (owner, receipt_id))
    receipt = cur.fetchone()
    if receipt is None:
        raise RollbackRefused("target_not_accepted")
    _check_accepted(cur, owner, receipt)
    source_kind = str(receipt[0])
    provider = _snap.FENCED_SOURCES.get(source_kind)
    if provider is not None:
        try:
            _snap._check_erasure_fence(  # pylint: disable=protected-access
                cur, owner, provider
            )
        except _snap.PublishRefused as exc:
            raise RollbackRefused(exc.code) from None
    _check_connector_fence(cur, req, int(current[1]))
    # 3. the decision
    stamp = _db_ts(now())
    facts = {
        "from_id": current[0],
        "from_no": int(current[1]),
        "to_id": tid,
        "to_no": int(tno),
        "to_source": source_kind,
        "to_prior_superseded_at": (
            None if prior_superseded is None else str(prior_superseded)
        ),
        "decided_at": stamp.isoformat(),
    }
    sha = decision_sha256(req, facts)
    decision_id = str(uuid.UUID(sha[:32]))
    result = RollbackResult(
        applied=apply,
        decision_id=decision_id,
        decision_sha256=sha,
        from_generation_id=current[0],
        from_generation_no=int(current[1]),
        to_generation_id=tid,
        to_generation_no=int(tno),
        to_source_kind=source_kind,
    )
    if not apply:
        conn.rollback()
        return result
    # 4. move the pointer: clear the current marker first (UNIQUE marker key)
    cur.execute(SQL_UNSET_CURRENT, (stamp, owner, current[0]))
    if cur.rowcount != 1:
        raise RollbackFailed("effective_pointer_moved")
    cur.execute(SQL_SET_TARGET, (owner, tid))
    if cur.rowcount != 1:
        raise RollbackFailed("target_pointer_moved")
    # #1643: the in-force history (as-of reads), same transaction
    _intervals.move(
        cur,
        (owner, req.account_id, req.resource),
        stamp,
        "rollback",
        (tid, int(tno)),
        RollbackFailed,
    )
    cur.execute(
        SQL_INSERT_DECISION,
        (
            decision_id,
            owner,
            req.account_id,
            req.resource,
            current[0],
            int(current[1]),
            tid,
            int(tno),
            source_kind,
            prior_superseded,
            "owner",
            req.channel,
            req.reason,
            sha,
            stamp,
        ),
    )
    conn.commit()
    return result


def rollback_pointer(
    conn: Any,
    req: RollbackRequest,
    *,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
) -> RollbackResult:
    """Run the checks and (``apply=True``) move the pointer; see the module docs.

    Raises :class:`RollbackRefused` (nothing written) or :class:`RollbackFailed`
    (rolled back; a retry is safe).
    """
    validate(req)
    cur = conn.cursor()
    try:
        _snap._check_session(cur, database)  # pylint: disable=protected-access
    except _snap.PublishRefused as exc:
        raise RollbackRefused(exc.code) from None
    for attempt in range(MAX_ATTEMPTS):
        cur.execute(SQL_ISOLATION)
        conn.begin()
        try:
            result = _rollback_txn(conn, cur, req, apply, now)
        except RollbackRefused as exc:
            _snap._rollback(conn)  # pylint: disable=protected-access
            logger.info("pointer rollback refused: %s", exc.code)
            raise
        except BaseException as exc:
            _snap._rollback(conn)  # pylint: disable=protected-access
            code = _snap._errno(exc)  # pylint: disable=protected-access
            if code == _snap.ER_LOCK_DEADLOCK and attempt < MAX_ATTEMPTS - 1:
                logger.info("pointer rollback deadlock: retrying")
                continue
            if isinstance(exc, RollbackFailed):
                raise
            if isinstance(
                exc, _snap._db_error_types()  # pylint: disable=protected-access
            ):
                raise RollbackFailed(
                    f"database error: {type(exc).__name__} errno={code}"
                ) from None
            raise
        logger.info(
            "pointer rollback %s: %s generation %d -> %d (decision %s)",
            "applied" if result.applied else "checked",
            req.resource,
            result.from_generation_no,
            result.to_generation_no,
            result.decision_id,
        )
        return result
    raise RollbackFailed("retries_exhausted")  # pragma: no cover


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None).isoformat() + "Z"
    return str(value)


def list_chain(
    conn: Any, owner_id: str, account_id: str, resource: str
) -> dict[str, Any]:
    """Return the account/resource chain and its rollback decisions (no amounts)."""
    if resource not in RESOURCES:
        raise RollbackRefused("unsupported_resource")
    if not (_is_id(owner_id) and _is_id(account_id)):
        raise RollbackRefused("invalid_id")
    cur = conn.cursor()
    cur.execute(SQL_LIST_CHAIN, (owner_id, account_id, resource))
    rows = cur.fetchall()
    cur.execute(SQL_LIST_DECISIONS, (owner_id, account_id, resource))
    decisions = cur.fetchall()
    head = max((int(r[1]) for r in rows), default=0)
    generations = [
        {
            "generation_id": r[0],
            "generation_no": int(r[1]),
            "effective": r[2] == 1,
            "valid_as_of": _iso(r[3]),
            "published_at": _iso(r[4]),
            "superseded_at": _iso(r[5]),
            "source_kind": r[6],
            "receipt_status": r[7],
            "completeness": r[8],
            "row_count": None if r[9] is None else int(r[9]),
        }
        for r in rows
    ]
    # #1625: a csv_legacy generation has no approval, so the POST refuses it
    # (target_not_accepted); never suggest it.
    approved = {r[0] for r in rows if r[10]}
    effective = next((g for g in generations if g["effective"]), None)
    # A hint, not a restriction: the newest earlier generation with a committed,
    # approved receipt whose source is not a fenced connector (PRD 21 step 3's
    # "last accepted non-SnapTrade generation"). The POST still runs every check.
    below = effective["generation_no"] if effective else head + 1
    suggested = next(
        (
            g
            for g in generations  # newest first
            if g["generation_no"] < below
            and g["receipt_status"] == "committed"
            and g["generation_id"] in approved
            and g["source_kind"] not in _snap.FENCED_SOURCES
        ),
        None,
    )
    for g in generations:
        g["suggested"] = g is suggested
    return {
        "account_id": account_id,
        "resource": resource,
        "effective_generation_id": effective and effective["generation_id"],
        "rolled_back": bool(effective and effective["generation_no"] < head),
        "generations": generations,
        "decisions": [
            {
                "decision_id": d[0],
                "from_generation_no": int(d[1]),
                "to_generation_no": int(d[2]),
                "to_source_kind": d[3],
                "channel": d[4],
                "decided_at": _iso(d[5]),
            }
            for d in decisions
        ],
    }


def list_accounts(conn: Any, owner_id: str) -> list[dict[str, Any]]:
    """Return the owner's accounts that have a chain: id and masked label only."""
    if not _is_id(owner_id):
        raise RollbackRefused("invalid_id")
    cur = conn.cursor()
    cur.execute(SQL_LIST_ACCOUNTS, (owner_id,))
    return [
        {"account_id": r[0], "label": "" if r[1] is None else str(r[1])}
        for r in cur.fetchall()
    ]


def connect_rollback(
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> Any:
    """Open a ``pdp_pointer_rollback`` connection from ``PDP_POINTER_ROLLBACK_DB_*``."""
    if database in REFUSED_DATABASES:
        raise RollbackRefused("refused_database")
    conn = connect(database, env_prefix=ENV_PREFIX)
    autocommit = getattr(conn, "autocommit", None)
    if callable(autocommit):
        autocommit(False)
    return conn


class MySqlPointerRollbackStore:
    """Route storage: one short-lived ``pdp_pointer_rollback`` connection per call."""

    def __init__(
        self,
        connect: Callable[[], Any] | None = None,
        database: str = PORTFOLIO_DATABASE,
    ) -> None:
        """``connect`` defaults to :func:`connect_rollback`."""
        self._connect = connect or (lambda: connect_rollback(database))
        self._database = database

    def list(self, owner_id: str, account_id: str, resource: str) -> dict[str, Any]:
        """See :func:`list_chain`."""
        conn = self._connect()
        try:
            return list_chain(conn, owner_id, account_id, resource)
        finally:
            for action in ("rollback", "close"):
                try:
                    getattr(conn, action)()
                except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                    logger.debug("rollback store cleanup failed")

    def accounts(self, owner_id: str) -> list[dict[str, Any]]:
        """See :func:`list_accounts`."""
        conn = self._connect()
        try:
            return list_accounts(conn, owner_id)
        finally:
            for action in ("rollback", "close"):
                try:
                    getattr(conn, action)()
                except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                    logger.debug("rollback store cleanup failed")

    def rollback(self, req: RollbackRequest, *, apply: bool) -> RollbackResult:
        """See :func:`rollback_pointer`."""
        conn = self._connect()
        try:
            return rollback_pointer(conn, req, apply=apply, database=self._database)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                logger.debug("rollback store close failed")


def store_from_env() -> MySqlPointerRollbackStore | None:
    """Return the MySQL store when ``PDP_POINTER_ROLLBACK_DB_USER`` is set, else None."""
    if os.environ.get(f"{ENV_PREFIX}USER", "").strip():
        return MySqlPointerRollbackStore()
    return None


# ---- operator CLI -------------------------------------------------------------

LEGACY_REASON_FLAG = "--reason"


def _has_legacy_reason(argv: Sequence[str]) -> bool:
    """Return True when argv carries the removed inline ``--reason`` anywhere."""
    return any(
        arg == LEGACY_REASON_FLAG or arg.startswith(f"{LEGACY_REASON_FLAG}=")
        for arg in argv
    )


def _parser() -> argparse.ArgumentParser:
    # argparse errors print a fixed code, never the offending token (#1740)
    p = QuietArgumentParser(
        prog="python -m portfolio_utils.portfolio_db.publish.pointer_rollback",
        allow_abbrev=False,
        description=(
            "Owner-approved rollback of one account/resource's effective "
            "generation (#1640). Dry run unless --apply. Needs the "
            "PDP_POINTER_ROLLBACK_DB_* settings of the owner's rollback user "
            f"and {OWNER_ID_ENV}."
        ),
    )
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("list", "rollback"):
        # no prefix matching: the removed inline ``--reason`` must not be taken
        # as an abbreviation of ``--reason-file`` (#1696)
        s = sub.add_parser(name, allow_abbrev=False)
        s.add_argument("--owner", required=True)
        s.add_argument("--account", required=True)
        s.add_argument("--resource", required=True, choices=RESOURCES)
        if name == "rollback":
            s.add_argument("--to", required=True, help="target generation id")
            s.add_argument(
                "--expect-current",
                required=True,
                help="generation id the operator saw as effective",
            )
            s.add_argument(
                "--reason-file",
                required=True,
                help="file with a one-line reason; only its unsalted SHA-256 "
                "is stored, which a dictionary can guess, so never put secrets, "
                "credentials, account numbers or personal data in it",
            )
            s.add_argument("--apply", action="store_true")
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    connect: Callable[[], Any] | None = None,
    out: Callable[[str], None] = print,
    environ: Mapping[str, str] | None = None,
) -> int:
    """CLI entry point: 0 ok, 2 refused, 1 failure. Prints JSON (ids, codes).

    Refuses before connecting unless ``--owner`` is the configured owner
    (``IMPORT_WIZARD_OWNER_ID``) and, for ``rollback``, the reason file is
    readable and valid. ``environ`` defaults to ``os.environ``.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if _has_legacy_reason(argv):
        # before argparse: its errors would echo the reason text (#1714)
        out(json.dumps({"refused": "reason_flag_removed"}))
        return 2
    args = _parser().parse_args(argv)
    env = os.environ if environ is None else environ
    reason: str | None = None
    try:
        check_owner(args.owner, env)
        if args.command == "rollback":
            reason = f"sha256:{reason_digest(args.reason_file)}"
    except Refused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    try:
        conn = (connect or connect_rollback)()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        out(json.dumps({"error": "connect_failed", "class": type(exc).__name__}))
        return 1
    try:
        if args.command == "list":
            body = list_chain(conn, args.owner, args.account, args.resource)
        else:
            req = RollbackRequest(
                owner_id=args.owner,
                account_id=args.account,
                resource=args.resource,
                to_generation_id=args.to,
                expected_current_generation_id=args.expect_current,
                reason=reason or "",
                channel="operator_cli",
            )
            body = rollback_pointer(conn, req, apply=args.apply).as_dict()
        out(json.dumps(body, sort_keys=True, default=str))
        return 0
    except RollbackRefused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    except RollbackFailed as exc:
        out(json.dumps({"error": str(exc)}))
        return 1
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            logger.debug("rollback CLI close failed")


if __name__ == "__main__":
    sys.exit(main())
