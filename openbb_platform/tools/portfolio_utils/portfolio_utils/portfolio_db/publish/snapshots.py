"""Atomic snapshot-generation publisher for positions and balances (FS-028, #1569).

Takes one reconciled, owner-approved snapshot candidate for one canonical account
and resource and publishes it into ``openbb_portfolio`` as one InnoDB transaction
(PRD 11.1, 13.7; FR-030, FR-032, FR-035; data-model 3.5 and 3.11):

* **Candidate identity** = owner + account + resource + source kind + provider
  as-of + adapter version + content hash (:attr:`SnapshotCandidate.candidate_sha256`).
  The content hash covers completeness, normalizer version and every row in exact
  decimal text with its VSTATE, in a row-order independent form. ``observed_at`` is
  not part of it, so the same batch fetched ten times is one candidate.
* **One transaction**: snapshot header + child rows + ``ingest_receipts`` row +
  generation pointer + lineage + privacy class commit together or not at all. The
  previous generation's ``effective_marker`` is cleared and the new one set in the
  same transaction (``UNIQUE(account_id, resource, effective_marker)``), so a
  reader at any isolation level sees either the old or the new generation, never
  both and never neither.
* **Complete empty** (``complete_empty``, zero rows) publishes like any other
  generation, so old holdings stop being selected. ``partial`` (and anything not
  verified complete) is refused before any SQL: it never replaces anything.
* **Out of order**: a candidate whose ``(valid_as_of, observed_at)`` is not newer
  than the effective generation's is stored as evidence with an ``archived``
  receipt and no generation; the pointer never moves backwards.
  After an owner-approved rollback (#1640) the effective generation may be
  older than the chain head; it is locked ``FOR UPDATE`` and a newer candidate
  supersedes it normally (the comparison is with the generation in force).
* **Exactly once**: ``UNIQUE(owner_id, target, candidate_sha256)`` on receipts.
  A retry after a crash (before or after commit) either finds nothing (InnoDB
  rolled back) and publishes, or finds the receipt and returns ``already_published``
  without writing. A racing duplicate fails on that key and resolves to a replay.
* **Policy epoch and approval re-checked inside the transaction** with locking
  reads (``FOR SHARE`` under REPEATABLE READ, so a concurrent pause that inserts a
  new epoch waits until this commit or rollback). The candidate's epoch and the
  approving decision's epoch must both equal the current epoch, and the decision
  must be ``accepted`` and name this exact ``candidate_ref``; any hold or rejection
  naming the same ref refuses it (``approval_overridden``, #1606). An owner
  approval must also carry this candidate's hash as its ``owner_review_sha256``
  (``approval_hash_mismatch``, #1626; see :func:`check_owner_review`).
* **Connector fence** (FS-038 #1579, FR-042, SC-011): for a connector source
  (``snaptrade``) the owner's binding must be ``ready`` and its consent active,
  read with ``FOR SHARE`` right after the epoch (a control change takes the
  epoch lock ``FOR UPDATE`` before it touches the binding, so it waits for this
  transaction). A paused, disconnected, verifying or otherwise not-ready
  binding, or a revoked consent, refuses the candidate even when its epoch is
  current. CSV and manual sources are not fenced by the connector (AT-25).
  The account must also have an open ``included`` ``account_source_links`` row
  of the candidate's source kind, read ``FOR SHARE`` in the same transaction
  (``source_link_missing`` / ``source_kind_mismatch``, #1630).
* **Erasure fence** (FS-039 #1580): for a connector source, the tombstone
  ledger must be fully re-applied to the database (backup-restore fence) and
  the binding must not be erased (``restore_fence_closed`` /
  ``connector_erased``); an unconfigured or damaged ledger also refuses, and
  so does one that does not extend the owner's DB anchor (#1637:
  ``ledger_truncated`` / ``ledger_replaced``). It runs right after the chain
  lock and **before** the replay lookup (#1637), so a retry of a candidate
  committed before an erasure, or against a tampered ledger, is refused rather
  than reported as ``already_published``. The duplicate-key replay path runs
  it too.
* **In-force history** (#1643): the chain's open interval in
  ``canonical_generation_intervals`` is closed and the new generation's opened
  at the publish instant, in the same transaction (:mod:`..intervals`).
* Runs as ``pdp_publisher``: SELECT/INSERT on facts, receipts, generations, lineage
  and privacy; column UPDATE ``(effective_marker, superseded_at)`` on generations;
  SELECT/INSERT and column UPDATE ``(in_force_to)`` on the intervals;
  SELECT on decisions and (``migrate_compat`` phase 2) ``policy_epochs`` plus
  the fence columns of ``connector_bindings`` and ``consent_policies``, and
  (``migrate_connector_guards`` phase 2) the link columns of
  ``account_source_links``.

Money stays :class:`~decimal.Decimal`; nothing is rounded, quantized or coerced.
A value with more digits than its column (data-model 1.2) is refused. Zero, null,
absent and unsupported stay distinct through the paired ``*_state`` columns.
Logs and exceptions carry codes, ids and counts only, never values.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from portfolio_utils.snaptrade_normalize.types import (
    MONEY,
    PRICE,
    UNITS,
    Amount,
    FieldState,
    ScaleSpec,
)

from .. import intervals as _intervals
from .._migrate import default_connect
from ..connector_control import CONSENT_MAX_AGE, LedgerAnchor
from ..erasure_ledger import (
    LedgerError,
    anchor_refusal,
    fence_refusal,
    ledger_from_env,
)
from ..reconciliation.types import canon_amount, sha256_json

logger = logging.getLogger(__name__)

PUBLISHER_VERSION = "portfolio-db-snapshot-publisher/1"
PORTFOLIO_DATABASE = "openbb_portfolio"
REFUSED_DATABASES = frozenset(
    {"openbb_fmp_cache_test", "openbb_fmp_cache", "openbb_snaptrade_cache"}
)
ENV_PREFIX = "PDP_PUBLISHER_DB_"

RESOURCES = ("positions", "balances")
PUBLISHABLE_SOURCES = ("snaptrade", "csv_import", "manual")  # csv_legacy: importer
COMPLETE = "complete"
COMPLETE_EMPTY = "complete_empty"
RECEIPT_TARGET = {r: f"snapshot:{r}" for r in RESOURCES}
COUNTED_IN_CASH = ("yes", "no", "unresolved")
SIGN_CONVENTIONS = ("asset_positive", "liability_positive")

OUTCOME_PUBLISHED = "published"
OUTCOME_ARCHIVED = "archived_older"
OUTCOME_REPLAYED = "already_published"

FAULT_STAGES = (
    "locked",
    "checked",
    "snapshot",
    "children",
    "receipt",
    "superseded",
    "generation",
    "lineage",
    "before_commit",
)
MAX_ATTEMPTS = 3
ER_DUP_ENTRY = 1062
ER_LOCK_DEADLOCK = 1213

# ---- SQL (named so tests can assert order and locking) -----------------------

SQL_DATABASE = "SELECT DATABASE()"
SQL_SQL_MODE = "SELECT @@SESSION.sql_mode"
# Gap locks (and so the epoch re-check) need REPEATABLE READ; set per transaction.
SQL_ISOLATION = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
SESSION_SQL = (SQL_DATABASE, SQL_SQL_MODE, SQL_ISOLATION)

SQL_LOCK_CHAIN = (
    "SELECT id, generation_no, effective_marker, valid_as_of, snapshot_id "
    "FROM canonical_generations WHERE owner_id = %s AND account_id = %s "
    "AND resource = %s ORDER BY generation_no DESC LIMIT 1 FOR UPDATE"
)
# #1640: after an owner rollback the effective generation is not the chain head;
# lock it too (same columns as the head) so the supersede moves the right row.
SQL_LOCK_EFFECTIVE = (
    "SELECT id, generation_no, effective_marker, valid_as_of, snapshot_id "
    "FROM canonical_generations WHERE owner_id = %s AND account_id = %s "
    "AND resource = %s AND effective_marker = 1 FOR UPDATE"
)
SQL_RECEIPT = (
    "SELECT id, status FROM ingest_receipts WHERE owner_id = %s AND target = %s "
    "AND candidate_sha256 = %s FOR SHARE"
)
SQL_EPOCHS = "SELECT epoch FROM policy_epochs WHERE owner_id = %s FOR SHARE"
SQL_CONNECTOR_STATES = (
    "SELECT state FROM connector_bindings WHERE owner_id = %s AND provider = %s "
    "FOR SHARE"
)
SQL_ACTIVE_CONSENT = (
    "SELECT approved_at FROM consent_policies WHERE owner_id = %s "
    "AND provider = %s AND revoked_at IS NULL FOR SHARE"
)
# FS-039 (#1580) erasure fence: tombstones of the owner, and its binding ids.
SQL_TOMBSTONES = (
    "SELECT id, binding_id FROM erasure_tombstones WHERE owner_id = %s "
    "AND provider = %s FOR SHARE"
)
# #1637: the owner's ledger tail anchor (the file must extend it)
SQL_LEDGER_ANCHOR = (
    "SELECT entry_count, tail_sha256 FROM erasure_ledger_anchors "
    "WHERE owner_id = %s FOR SHARE"
)
SQL_BINDING_IDS = (
    "SELECT id FROM connector_bindings WHERE owner_id = %s AND provider = %s "
    "FOR SHARE"
)
# source_kind -> connector provider whose lifecycle fences publication
FENCED_SOURCES = {"snaptrade": "snaptrade"}
# #1630: source kinds of the account's open included links, read FOR SHARE so a
# concurrent link close waits for this transaction (column grant in
# migrate_connector_guards).
SQL_SOURCE_LINK_KINDS = (
    "SELECT source_kind FROM account_source_links WHERE owner_id = %s "
    "AND account_id = %s AND link_state = 'included' AND active_marker = 1 "
    "FOR SHARE"
)
SQL_APPROVAL = (
    "SELECT outcome, candidate_ref, policy_epoch FROM reconciliation_decisions "
    "WHERE owner_id = %s AND id = %s FOR SHARE"
)
# Every decision naming the same ref (#1606): an owner rejection or any hold or
# rejection recorded after the approval wins over it, unless the owner released
# that hold for this exact candidate hash (#1626). Locking read, same txn.
SQL_REF_DECISIONS = (
    "SELECT id, outcome, decided_by, discrepancy_class, owner_review_sha256 "
    "FROM reconciliation_decisions "
    "WHERE owner_id = %s AND candidate_ref = %s ORDER BY id FOR SHARE"
)
# #1578: an automatic approval publishes only while its approval policy is still
# open. A pause (gate) or revoke (owner) ends the row; FOR SHARE waits for an
# in-flight pause and sees it once committed.
SQL_DECISION_POLICY = (
    "SELECT decided_by, approval_policy_id FROM reconciliation_decisions "
    "WHERE owner_id = %s AND id = %s FOR SHARE"
)
SQL_POLICY_OPEN = (
    "SELECT effective_to FROM approval_policies WHERE owner_id = %s AND id = %s "
    "FOR SHARE"
)
# #1626: an owner approval is bound to the candidate hash the owner reviewed.
SQL_OWNER_REVIEW = (
    "SELECT decided_by, owner_review_sha256 FROM reconciliation_decisions "
    "WHERE owner_id = %s AND id = %s FOR SHARE"
)
SQL_SNAPSHOT_OBSERVED = (
    "SELECT observed_at FROM account_snapshots WHERE owner_id = %s AND id = %s"
)
SQL_REPLAY_SNAPSHOT = (
    "SELECT id, row_count FROM account_snapshots WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s AND source_kind = %s "
    "AND candidate_sha256 = %s"
)
SQL_REPLAY_GENERATION = (
    "SELECT id, generation_no FROM canonical_generations "
    "WHERE owner_id = %s AND receipt_id = %s"
)
SQL_SUPERSEDE = (
    "UPDATE canonical_generations SET effective_marker = NULL, superseded_at = %s "
    "WHERE owner_id = %s AND id = %s AND effective_marker = 1"
)


def _insert(table: str, columns: tuple[str, ...]) -> str:
    cols = ", ".join(columns)
    marks = ", ".join(["%s"] * len(columns))
    return f"INSERT INTO {table} ({cols}) VALUES ({marks})"  # noqa: S608


SNAPSHOT_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "resource",
    "source_kind",
    "valid_as_of",
    "observed_at",
    "completeness",
    "row_count",
    "candidate_sha256",
    "source_ref",
    "adapter_version",
    "normalizer_version",
)
_POSITION_AMOUNTS = (
    ("units", UNITS),
    ("price", PRICE),
    ("market_value", MONEY),
    ("cost_basis_total", MONEY),
    ("cost_basis_per_unit", PRICE),
)
POSITION_COLUMNS = (
    "owner_id",
    "snapshot_id",
    "instrument_id",
    "position_discriminator",
    "row_kind",
    *(c for name, _ in _POSITION_AMOUNTS for c in (name, f"{name}_state")),
    "currency",
    "cash_equivalent",
    "counted_in_cash",
    "acquired_date",
    "term",
    "share_source",
)
BALANCE_COLUMNS = (
    "owner_id",
    "snapshot_id",
    "component",
    "currency",
    "amount",
    "amount_state",
    "sign_convention",
)
RECEIPT_COLUMNS = (
    "id",
    "owner_id",
    "candidate_sha256",
    "source_kind",
    "target",
    "approval_ref",
    "policy_epoch",
    "record_counts",
    "status",
    "committed_at",
)
GENERATION_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "resource",
    "generation_no",
    "snapshot_id",
    "receipt_id",
    "valid_as_of",
    "published_at",
    "effective_marker",
)
LINEAGE_COLUMNS = (
    "owner_id",
    "canonical_table",
    "canonical_ref",
    "source_kind",
    "source_ref",
    "normalizer_version",
    "receipt_id",
)
PRIVACY_COLUMNS = (
    "owner_id",
    "subject_table",
    "subject_ref",
    "class",
    "propagated_from",
    "assigned_at",
)
SQL_INSERT_SNAPSHOT = _insert("account_snapshots", SNAPSHOT_COLUMNS)
SQL_INSERT_POSITION = _insert("position_snapshots", POSITION_COLUMNS)
SQL_INSERT_BALANCE = _insert("balances", BALANCE_COLUMNS)
SQL_INSERT_RECEIPT = _insert("ingest_receipts", RECEIPT_COLUMNS)
SQL_INSERT_GENERATION = _insert("canonical_generations", GENERATION_COLUMNS)
SQL_INSERT_LINEAGE = _insert("source_lineage", LINEAGE_COLUMNS)
SQL_INSERT_PRIVACY = _insert("privacy_classifications", PRIVACY_COLUMNS)


# ---- errors and types ----------------------------------------------------------


class PublishError(RuntimeError):
    """Base error. The message is a code (or class name and errno), never a value."""


class PublishRefused(PublishError):
    """The candidate may not be published; nothing was written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PublishFailed(PublishError):
    """The transaction failed and was rolled back; safe to retry."""


@dataclass(frozen=True)
class PositionRow:
    """One canonical ``position_snapshots`` row (values hidden from repr)."""

    instrument_id: str
    position_discriminator: str
    currency: str
    units: Amount
    price: Amount
    market_value: Amount
    cost_basis_total: Amount
    cost_basis_per_unit: Amount
    row_kind: str = "position"
    cash_equivalent: bool | None = None
    counted_in_cash: str = "unresolved"
    acquired_date: date | None = field(default=None, repr=False)
    term: str | None = None
    share_source: str | None = None

    def key(self) -> tuple[str, str]:
        """``UNIQUE(snapshot_id, instrument_id, position_discriminator)``."""
        return (self.instrument_id, self.position_discriminator)

    def canonical(self) -> list[Any]:
        """Hashable exact form (decimal text, states, never floats)."""
        return [
            self.instrument_id,
            self.position_discriminator,
            self.row_kind,
            self.currency,
            *(canon_amount(getattr(self, name)) for name, _ in _POSITION_AMOUNTS),
            self.cash_equivalent,
            self.counted_in_cash,
            None if self.acquired_date is None else self.acquired_date.isoformat(),
            self.term,
            self.share_source,
        ]


@dataclass(frozen=True)
class BalanceRow:
    """One canonical ``balances`` row: one component in one currency."""

    component: str
    currency: str
    amount: Amount
    sign_convention: str = "asset_positive"

    def key(self) -> tuple[str, str]:
        """``UNIQUE(snapshot_id, component, currency)``."""
        return (self.component, self.currency)

    def canonical(self) -> list[Any]:
        """Hashable exact form."""
        return [
            self.component,
            self.currency,
            canon_amount(self.amount),
            self.sign_convention,
        ]


def _db_ts(value: datetime) -> datetime:
    """UTC naive ``DATETIME(6)`` value of an aware datetime."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class SnapshotCandidate:
    """A reconciled, approved snapshot of one account and resource."""

    owner_id: str
    account_id: str
    resource: str
    source_kind: str
    valid_as_of: datetime
    observed_at: datetime
    completeness: str
    adapter_version: str
    normalizer_version: str
    source_ref: str
    policy_epoch: int
    positions: tuple[PositionRow, ...] = ()
    balances: tuple[BalanceRow, ...] = ()

    @property
    def rows(self) -> tuple[PositionRow | BalanceRow, ...]:
        """The rows of this candidate's resource."""
        return self.positions if self.resource == "positions" else self.balances

    @property
    def content_sha256(self) -> str:
        """Hash of completeness, normalizer version and the rows (order-free)."""
        rows = sorted(json.dumps(r.canonical(), sort_keys=True) for r in self.rows)
        return sha256_json(
            {
                "v": PUBLISHER_VERSION,
                "completeness": self.completeness,
                "normalizer": self.normalizer_version,
                "rows": rows,
            }
        )

    @property
    def candidate_sha256(self) -> str:
        """Identity: account + resource + as-of + adapter version + content hash."""
        return sha256_json(
            {
                "v": PUBLISHER_VERSION,
                "owner": self.owner_id,
                "account": self.account_id,
                "resource": self.resource,
                "source": self.source_kind,
                "as_of": _db_ts(self.valid_as_of).isoformat(),
                "adapter": self.adapter_version,
                "content": self.content_sha256,
            }
        )

    @property
    def candidate_ref(self) -> str:
        """``reconciliation_decisions.candidate_ref`` an approval must name."""
        return f"snapshot:{self.candidate_sha256}"


@dataclass(frozen=True)
class PublishResult:
    """Ids and counts of one publish call (no values)."""

    outcome: str
    receipt_id: str
    receipt_status: str
    snapshot_id: str | None
    generation_id: str | None
    generation_no: int | None
    superseded_generation_id: str | None
    row_count: int


# ---- validation (pure, before any SQL) ------------------------------------------


def _check_id(value: Any) -> None:
    if not isinstance(value, str) or len(value) != 36:
        raise PublishRefused("invalid_id")
    try:
        uuid.UUID(value)
    except ValueError:
        raise PublishRefused("invalid_id") from None


def _check_text(value: Any, limit: int, *, optional: bool = False) -> None:
    if value is None and optional:
        return
    if not isinstance(value, str):
        raise PublishRefused("invalid_text")
    if len(value) > limit:
        raise PublishRefused("too_long")


def _check_currency(value: Any) -> None:
    if not (
        isinstance(value, str)
        and len(value) == 3
        and value.isascii()
        and value.isalpha()
        and value.isupper()
    ):
        raise PublishRefused("invalid_currency")


def check_amount(amount: Any, spec: ScaleSpec) -> None:
    """Refuse a value that is not an exact, in-range decimal for its column."""
    if not isinstance(amount, Amount) or not isinstance(amount.state, FieldState):
        raise PublishRefused("not_an_amount")
    value = amount.value
    if amount.state is not FieldState.VALUE:
        if value is not None:
            raise PublishRefused("state_mismatch")
        return
    if value is None:
        raise PublishRefused("state_mismatch")
    if not isinstance(value, Decimal) or not value.is_finite():
        raise PublishRefused("not_exact_decimal")
    if value == 0:
        return
    _sign, digits, exp = value.normalize().as_tuple()
    exponent = int(exp)  # finite, so never 'n'/'N'/'F'
    fraction = max(-exponent, 0)
    integer = max(len(digits) + exponent, 0)
    if fraction > spec.scale or integer > spec.precision - spec.scale:
        raise PublishRefused("scale_overflow")


def _check_position(row: Any) -> None:
    if not isinstance(row, PositionRow):
        raise PublishRefused("resource_rows_mismatch")
    _check_id(row.instrument_id)
    _check_text(row.position_discriminator, 64)
    if row.row_kind != "position":
        raise PublishRefused("unsupported_row_kind")
    _check_currency(row.currency)
    for name, spec in _POSITION_AMOUNTS:
        check_amount(getattr(row, name), spec)
    if row.cash_equivalent not in (None, True, False):
        raise PublishRefused("invalid_flag")
    if row.counted_in_cash not in COUNTED_IN_CASH:
        raise PublishRefused("invalid_enum")
    if row.acquired_date is not None and (
        isinstance(row.acquired_date, datetime)
        or not isinstance(row.acquired_date, date)
    ):
        raise PublishRefused("invalid_date")
    _check_text(row.term, 10, optional=True)
    _check_text(row.share_source, 50, optional=True)


def _check_balance(row: Any) -> None:
    if not isinstance(row, BalanceRow):
        raise PublishRefused("resource_rows_mismatch")
    _check_text(row.component, 48)
    if not row.component:
        raise PublishRefused("invalid_text")
    _check_currency(row.currency)
    check_amount(row.amount, MONEY)
    if row.sign_convention not in SIGN_CONVENTIONS:
        raise PublishRefused("invalid_enum")


def validate_candidate(c: SnapshotCandidate) -> None:
    """Refuse (with a code) anything the publisher must not write."""
    if c.resource not in RESOURCES:
        raise PublishRefused("unsupported_resource")
    if c.source_kind not in PUBLISHABLE_SOURCES:
        raise PublishRefused("unsupported_source_kind")
    if c.completeness not in (COMPLETE, COMPLETE_EMPTY):
        raise PublishRefused("incomplete_snapshot")  # FR-032: never replaces
    _check_id(c.owner_id)
    _check_id(c.account_id)
    for ts in (c.valid_as_of, c.observed_at):
        if not isinstance(ts, datetime) or ts.tzinfo is None:
            raise PublishRefused("naive_timestamp")
    _check_text(c.adapter_version, 32)
    _check_text(c.normalizer_version, 32)
    _check_text(c.source_ref, 200)
    if not isinstance(c.policy_epoch, int) or c.policy_epoch < 0:
        raise PublishRefused("invalid_epoch")
    other = c.balances if c.resource == "positions" else c.positions
    if other:
        raise PublishRefused("resource_rows_mismatch")
    rows = c.rows
    if (c.completeness == COMPLETE) != bool(rows):
        raise PublishRefused("row_count_mismatch")
    check = _check_position if c.resource == "positions" else _check_balance
    for row in rows:
        check(row)
    if len({r.key() for r in rows}) != len(rows):
        raise PublishRefused("duplicate_row_key")


# ---- database flow -------------------------------------------------------------


def _errno(exc: BaseException) -> int | None:
    code = exc.args[0] if exc.args else None
    return code if isinstance(code, int) else None


def _db_error_types() -> tuple[type[BaseException], ...]:
    try:
        import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    except ImportError:  # pragma: no cover
        return ()
    return (pymysql.MySQLError,)


def _rollback(conn: Any) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        logger.warning("rollback failed after a publish error (connection lost)")


def _check_session(cur: Any, database: str) -> None:
    cur.execute(SQL_DATABASE)
    row = cur.fetchone()
    name = row[0] if row else None
    if name != database or name in REFUSED_DATABASES:
        raise PublishRefused("refused_database")
    cur.execute(SQL_SQL_MODE)
    row = cur.fetchone()
    mode = str(row[0] if row else "")
    if "STRICT_TRANS_TABLES" not in mode and "STRICT_ALL_TABLES" not in mode:
        raise PublishRefused("non_strict_session")


def _replay_result(cur: Any, c: SnapshotCandidate, receipt: tuple) -> PublishResult:
    receipt_id, status = receipt[0], receipt[1]
    cur.execute(
        SQL_REPLAY_SNAPSHOT,
        (c.owner_id, c.account_id, c.resource, c.source_kind, c.candidate_sha256),
    )
    snap = cur.fetchone()
    cur.execute(SQL_REPLAY_GENERATION, (c.owner_id, receipt_id))
    gen = cur.fetchone()
    return PublishResult(
        outcome=OUTCOME_REPLAYED,
        receipt_id=receipt_id,
        receipt_status=status,
        snapshot_id=snap[0] if snap else None,
        generation_id=gen[0] if gen else None,
        generation_no=int(gen[1]) if gen else None,
        superseded_generation_id=None,
        row_count=int(snap[1]) if snap else 0,
    )


def _replay_lookup(conn: Any, cur: Any, c: SnapshotCandidate) -> PublishResult | None:
    cur.execute(SQL_ISOLATION)
    conn.begin()
    try:
        # #1637: an erasure fence refusal wins over a replayed success
        _check_source_erasure(cur, c.owner_id, c.source_kind)
        cur.execute(
            SQL_RECEIPT,
            (c.owner_id, RECEIPT_TARGET[c.resource], c.candidate_sha256),
        )
        row = cur.fetchone()
        return _replay_result(cur, c, row) if row else None
    finally:
        _rollback(conn)


def _current_epoch(cur: Any, owner_id: str) -> int:
    cur.execute(SQL_EPOCHS, (owner_id,))
    epochs = [int(r[0]) for r in cur.fetchall()]
    if not epochs:
        raise PublishRefused("no_policy_epoch")
    return max(epochs)


def _check_source_erasure(cur: Any, owner_id: str, source_kind: str) -> None:
    """Run :func:`_check_erasure_fence` for a connector source (no-op for CSV)."""
    provider = FENCED_SOURCES.get(source_kind)
    if provider is not None:
        _check_erasure_fence(cur, owner_id, provider)


def _check_connector_fence(
    cur: Any, owner_id: str, source_kind: str, now: datetime, *, erasure: bool = True
) -> None:
    """Refuse a connector-sourced candidate unless the connector is live.

    Consent must be unrevoked and younger than the control plane's maximum
    age (:data:`~..connector_control.CONSENT_MAX_AGE`, 365 days). Runs the
    erasure fence first unless the caller already ran it in this transaction
    (``erasure=False``; the publishers run it before the replay lookup).
    """
    provider = FENCED_SOURCES.get(source_kind)
    if provider is None:
        return
    if erasure:
        _check_erasure_fence(cur, owner_id, provider)
    cur.execute(SQL_CONNECTOR_STATES, (owner_id, provider))
    states = {str(r[0]) for r in cur.fetchall()}
    if not states:
        raise PublishRefused("connector_unconfigured")
    for blocked in ("disconnected", "paused"):
        if blocked in states:
            raise PublishRefused(f"connector_{blocked}")
    if states != {"ready"}:
        raise PublishRefused("connector_not_ready")
    cur.execute(SQL_ACTIVE_CONSENT, (owner_id, provider))
    approved = [r[0] for r in cur.fetchall()]
    if not approved:
        raise PublishRefused("consent_revoked")
    cutoff = _db_ts(now) - CONSENT_MAX_AGE
    if not any(a is not None and _db_ts(a) > cutoff for a in approved):
        raise PublishRefused("consent_expired")


def _check_source_link(
    cur: Any, owner_id: str, account_id: str, source_kind: str
) -> None:
    """Refuse a connector candidate for an account not linked to its source (#1630).

    The account must have an open (``active_marker = 1``) ``included``
    ``account_source_links`` row of the candidate's ``source_kind``; other open
    links (e.g. a kept legacy link) do not matter. Codes only, never values.
    """
    if source_kind not in FENCED_SOURCES:
        return
    cur.execute(SQL_SOURCE_LINK_KINDS, (owner_id, account_id))
    kinds = {str(r[0]) for r in cur.fetchall()}
    if not kinds:
        raise PublishRefused("source_link_missing")
    if source_kind not in kinds:
        raise PublishRefused("source_kind_mismatch")


def _check_erasure_fence(cur: Any, owner_id: str, provider: str) -> None:
    """FS-039 restore fence and resurrection guard (PRD 21, AT-20).

    The tombstone ledger (``PDP_ERASURE_LEDGER``, outside the database and its
    backups) must be fully present in ``erasure_tombstones``: after a backup
    restore it is not, and nothing publishes until the tombstones are
    re-applied (``restore_fence_closed``). A binding that was erased never
    publishes again (``connector_erased``), even if a restore made it ``ready``.
    An unconfigured, missing or damaged ledger refuses too (fail closed), and
    so does one that does not extend the owner's DB anchor (#1637:
    ``ledger_truncated`` / ``ledger_replaced``).
    """
    try:
        entries, chain = ledger_from_env().state()
    except LedgerError as exc:
        raise PublishRefused(exc.code) from None
    cur.execute(SQL_LEDGER_ANCHOR, (owner_id,))
    row = cur.fetchone()
    anchor = None if row is None else LedgerAnchor(int(row[0]), str(row[1]))
    reason = anchor_refusal(chain, anchor)
    if reason:
        raise PublishRefused(reason)
    ledger = [t for t in entries if t.provider == provider]
    cur.execute(SQL_TOMBSTONES, (owner_id, provider))
    rows = cur.fetchall()
    if fence_refusal(ledger, owner_id, (r[1] for r in rows)):
        raise PublishRefused("restore_fence_closed")
    erased = {r[1] for r in rows} | {
        t.binding_id for t in ledger if t.owner_id == owner_id
    }
    cur.execute(SQL_BINDING_IDS, (owner_id, provider))
    if any(r[0] in erased for r in cur.fetchall()):
        raise PublishRefused("connector_erased")


def _check_approval(cur: Any, c: SnapshotCandidate, ref: str, epoch: int) -> None:
    cur.execute(SQL_APPROVAL, (c.owner_id, ref))
    row = cur.fetchone()
    if row is None:
        raise PublishRefused("approval_missing")
    outcome, candidate_ref, decision_epoch = row
    if outcome != "accepted":
        raise PublishRefused("approval_not_accepted")
    if candidate_ref != c.candidate_ref:
        raise PublishRefused("approval_mismatch")
    if int(decision_epoch) != epoch:
        raise PublishRefused("policy_epoch_changed")
    cur.execute(SQL_REF_DECISIONS, (c.owner_id, c.candidate_ref))
    if blocking_decisions(cur.fetchall(), ref, candidate_sha256=c.candidate_sha256):
        raise PublishRefused("approval_overridden")


def check_auto_policy_open(cur: Any, owner_id: str, ref: str) -> None:
    """Refuse an ``auto_policy`` decision whose approval policy has ended (#1578).

    The gate persists automatic decisions before publication; a pause or revoke
    that lands in between ends the policy row (a pause does not bump the epoch),
    so the publisher re-checks it inside its own transaction. Owner decisions
    never depend on a policy and are not checked here.
    """
    cur.execute(SQL_DECISION_POLICY, (owner_id, ref))
    row = cur.fetchone()
    if row is None or row[0] != "auto_policy":
        return
    if row[1] is None:
        raise PublishRefused("approval_policy_ended")
    cur.execute(SQL_POLICY_OPEN, (owner_id, row[1]))
    found = cur.fetchone()
    if found is None or found[0] is not None:
        raise PublishRefused("approval_policy_ended")


def check_owner_review(
    cur: Any, owner_id: str, ref: str, candidate_sha256: str
) -> None:
    """Refuse an approval the owner gave to another candidate (#1626).

    Every decision that is not an ``auto_policy`` row (an owner approval, or a
    value the publisher does not know) must carry ``owner_review_sha256`` equal
    to the candidate being published: the hash of the exact candidate the owner
    reviewed in the API sync batches review (#1571). An activity batch's hash
    covers every revision ref, so a subset of a reviewed batch (a correction
    without its companion rows, a batch missing a cancellation) has another
    hash and cannot publish on the owner's per-row approvals. A missing hash
    (``NULL``) is refused too: fail closed. ``auto_policy`` rows have no review
    hash; :func:`check_auto_policy_open` checks those.
    """
    cur.execute(SQL_OWNER_REVIEW, (owner_id, ref))
    row = cur.fetchone()
    if row is None:
        raise PublishRefused("approval_missing")
    if row[0] == "auto_policy":
        return
    if row[1] is None or row[1] != candidate_sha256:
        raise PublishRefused("approval_hash_mismatch")


OUTCOME_HELD = "deferred"
OUTCOME_RELEASED = "released"
DECIDED_BY_OWNER = "owner"


def owner_hold_blocks(decisions: Any, candidate_sha256: str | None) -> bool:
    """Whether an owner hold still stops ``candidate_sha256`` (#1606, #1626).

    ``decisions`` are ``(outcome, decided_by, owner_review_sha256)`` triples for
    one ref. A hold is final for its candidate unless the owner releases it for
    the same ref **and** the same reviewed hash: an owner ``released`` row
    bound to that hash. Rows are append-only, so the state is counted, never
    ordered: per hash, the hold is released while the owner's releases are at
    least as many as the owner's holds (a hold after a release holds again).

    The ref is blocked while **any** hash still has an unreleased owner hold,
    whichever hash the candidate carries: an unreleased hold of another hash
    blocks this one too, and a release of hash A never frees hash B (to free B
    the owner holds and releases B). Owner decision 2026-12-18: **a release
    clears the hold.** Once every owner hold on the ref is released the ref is
    unblocked, so a newer candidate B that was never held is not blocked by
    A's released hold, and a ref that recurs across batch hashes is not
    blocked for good. Unblocked is not approved: B still publishes only on an
    owner approval bound to B's own hash (:func:`check_owner_review`). A
    release by anyone but the owner never counts; without a candidate hash
    (``None``) no release is honoured.
    """
    holds: dict[Any, int] = {}
    releases: dict[Any, int] = {}
    for outcome, decided_by, review in decisions:
        if decided_by != DECIDED_BY_OWNER:
            continue
        if outcome == OUTCOME_HELD:
            holds[review] = holds.get(review, 0) + 1
        elif outcome == OUTCOME_RELEASED:
            releases[review] = releases.get(review, 0) + 1
    if not holds:
        return False
    if candidate_sha256 is None:
        return True
    return any(n > releases.get(review, 0) for review, n in holds.items())


def blocking_decisions(
    rows: Any,
    approval_id: str,
    tolerated: Any = None,
    candidate_sha256: str | None = None,
) -> list:
    """Holds/rejections naming the approved ref that win over the approval (#1606).

    An owner rejection always wins. An owner hold wins unless the owner released
    it for this exact ``candidate_sha256`` (#1626, :func:`owner_hold_blocks`;
    rows carry ``owner_review_sha256`` as their fifth column, and without a
    candidate hash no release is honoured). An automatic hold or rejection wins
    too, unless the approval is the owner's own acceptance (only the owner
    releases a hold). ``tolerated(row)`` exempts specific automatic rows. An
    owner release row itself never blocks.
    """
    rows = [tuple(r) for r in rows]
    by_owner = any(r[0] == approval_id and r[2] == DECIDED_BY_OWNER for r in rows)
    released = candidate_sha256 is not None and not owner_hold_blocks(
        [(r[1], r[2], r[4] if len(r) > 4 else None) for r in rows],
        candidate_sha256,
    )
    out = []
    for r in rows:
        if r[1] == "accepted":
            continue
        if r[2] == DECIDED_BY_OWNER:
            if r[1] == OUTCOME_RELEASED or (r[1] == OUTCOME_HELD and released):
                continue
        elif by_owner or (tolerated and tolerated(r)):
            continue
        out.append(r)
    return out


def _position_params(owner: str, snapshot_id: str, row: PositionRow) -> tuple:
    amounts: list[Any] = []
    for name, _ in _POSITION_AMOUNTS:
        amount: Amount = getattr(row, name)
        amounts += [amount.value, amount.state.value]
    flag = None if row.cash_equivalent is None else int(row.cash_equivalent)
    return (
        owner,
        snapshot_id,
        row.instrument_id,
        row.position_discriminator,
        row.row_kind,
        *amounts,
        row.currency,
        flag,
        row.counted_in_cash,
        row.acquired_date,
        row.term,
        row.share_source,
    )


def _balance_params(owner: str, snapshot_id: str, row: BalanceRow) -> tuple:
    return (
        owner,
        snapshot_id,
        row.component,
        row.currency,
        row.amount.value,
        row.amount.state.value,
        row.sign_convention,
    )


def _insert_receipt(cur: Any, params: tuple) -> None:
    cur.execute(SQL_INSERT_RECEIPT, params)


def _noop(_stage: str) -> None:
    return None


def _publish_txn(  # pylint: disable=too-many-locals
    conn: Any,
    cur: Any,
    c: SnapshotCandidate,
    approval_ref: str,
    now: Callable[[], datetime],
    fault: Callable[[str], None],
) -> PublishResult:
    owner = c.owner_id
    sha = c.candidate_sha256
    target = RECEIPT_TARGET[c.resource]
    # 1. serialize publishers of this account/resource on the chain head
    cur.execute(SQL_LOCK_CHAIN, (owner, c.account_id, c.resource))
    head = cur.fetchone()
    fault("locked")
    # 2. erasure fence BEFORE the replay (#1637): a retry after an erasure, a
    #    restore or a tampered ledger is refused, never reported as replayed
    _check_source_erasure(cur, owner, c.source_kind)
    # 3. replay: already committed (crash after commit, retry, duplicate worker)
    cur.execute(SQL_RECEIPT, (owner, target, sha))
    receipt = cur.fetchone()
    if receipt is not None:
        result = _replay_result(cur, c, receipt)
        conn.rollback()
        return result
    # 4. policy epoch and approval, re-checked under locks inside this transaction
    epoch = _current_epoch(cur, owner)
    if epoch != c.policy_epoch:
        raise PublishRefused("policy_epoch_changed")
    _check_connector_fence(cur, owner, c.source_kind, now(), erasure=False)
    _check_source_link(cur, owner, c.account_id, c.source_kind)
    _check_approval(cur, c, approval_ref, epoch)
    check_owner_review(cur, owner, approval_ref, sha)
    check_auto_policy_open(cur, owner, approval_ref)
    fault("checked")
    # 5. newer than the effective generation? (older data never moves it back)
    as_of, observed = _db_ts(c.valid_as_of), _db_ts(c.observed_at)
    effective = None
    current = head if head is not None and head[2] == 1 else None
    if head is not None and current is None:
        # #1640: an owner rollback left an older generation effective; a newer
        # candidate supersedes it (compared with it, not with the chain head)
        cur.execute(SQL_LOCK_EFFECTIVE, (owner, c.account_id, c.resource))
        current = cur.fetchone()
    if current is not None:
        cur.execute(SQL_SNAPSHOT_OBSERVED, (owner, current[4]))
        obs = cur.fetchone()
        effective = (current[3], obs[0] if obs else current[3])
    newer = effective is None or (as_of, observed) > effective
    stamp = _db_ts(now())
    rows = c.rows
    # 6. evidence: header, rows, receipt
    snapshot_id = str(uuid.uuid4())
    cur.execute(
        SQL_INSERT_SNAPSHOT,
        (
            snapshot_id,
            owner,
            c.account_id,
            c.resource,
            c.source_kind,
            as_of,
            observed,
            c.completeness,
            len(rows),
            sha,
            c.source_ref,
            c.adapter_version,
            c.normalizer_version,
        ),
    )
    fault("snapshot")
    if c.resource == "positions":
        cur.executemany(
            SQL_INSERT_POSITION,
            [_position_params(owner, snapshot_id, r) for r in c.positions],
        )
    else:
        cur.executemany(
            SQL_INSERT_BALANCE,
            [_balance_params(owner, snapshot_id, r) for r in c.balances],
        )
    fault("children")
    receipt_id = str(uuid.uuid4())
    status = "committed" if newer else "archived"
    counts = json.dumps({"rows": len(rows), c.resource: len(rows)}, sort_keys=True)
    _insert_receipt(
        cur,
        (
            receipt_id,
            owner,
            sha,
            c.source_kind,
            target,
            approval_ref,
            epoch,
            counts,
            status,
            stamp,
        ),
    )
    fault("receipt")
    # 7. flip the pointer: clear the old marker, then set the new one
    superseded = None
    generation_id = None
    generation_no = None
    if newer:
        if effective is not None:
            cur.execute(SQL_SUPERSEDE, (stamp, owner, current[0]))
            if cur.rowcount != 1:
                raise PublishFailed("effective_pointer_moved")
            superseded = current[0]
            fault("superseded")
        generation_id = str(uuid.uuid4())
        generation_no = int(head[1]) + 1 if head is not None else 1
        cur.execute(
            SQL_INSERT_GENERATION,
            (
                generation_id,
                owner,
                c.account_id,
                c.resource,
                generation_no,
                snapshot_id,
                receipt_id,
                as_of,
                stamp,
                1,
            ),
        )
        # #1643: the chain's in-force history, same transaction
        _intervals.move(
            cur,
            (owner, c.account_id, c.resource),
            stamp,
            "publish",
            (generation_id, generation_no),
            PublishFailed,
        )
        fault("generation")
    # 8. lineage and the default AI-exclusion class (D5, PRD 15.3)
    cur.execute(
        SQL_INSERT_LINEAGE,
        (
            owner,
            "account_snapshots",
            snapshot_id,
            c.source_kind,
            c.source_ref,
            c.normalizer_version,
            receipt_id,
        ),
    )
    cur.execute(
        SQL_INSERT_PRIVACY,
        (
            owner,
            "account_snapshots",
            snapshot_id,
            "private_no_model",
            json.dumps({"source_kind": c.source_kind}),
            stamp,
        ),
    )
    fault("lineage")
    fault("before_commit")
    conn.commit()
    return PublishResult(
        outcome=OUTCOME_PUBLISHED if newer else OUTCOME_ARCHIVED,
        receipt_id=receipt_id,
        receipt_status=status,
        snapshot_id=snapshot_id,
        generation_id=generation_id,
        generation_no=generation_no,
        superseded_generation_id=superseded,
        row_count=len(rows),
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def publish_snapshot(
    conn: Any,
    candidate: SnapshotCandidate,
    *,
    approval_ref: str,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
    fault: Callable[[str], None] | None = None,
) -> PublishResult:
    """Publish ``candidate`` as one atomic generation; see the module docstring.

    ``conn`` is a DB-API connection for ``pdp_publisher`` (see
    :func:`connect_publisher`); ``approval_ref`` is the accepted
    ``reconciliation_decisions.id`` naming :attr:`SnapshotCandidate.candidate_ref`.
    ``fault`` is a test hook called at each of :data:`FAULT_STAGES`.
    Raises :class:`PublishRefused` (nothing written) or :class:`PublishFailed`
    (rolled back; retry is safe and exactly-once).
    """
    validate_candidate(candidate)
    if not approval_ref:
        raise PublishRefused("approval_missing")
    hook = fault or _noop
    cur = conn.cursor()
    _check_session(cur, database)
    for attempt in range(MAX_ATTEMPTS):
        cur.execute(SQL_ISOLATION)
        conn.begin()
        try:
            result = _publish_txn(conn, cur, candidate, approval_ref, now, hook)
        except PublishRefused as exc:
            _rollback(conn)
            logger.info("snapshot publish refused: %s", exc.code)
            raise
        except BaseException as exc:
            _rollback(conn)
            code = _errno(exc)
            if code == ER_DUP_ENTRY:
                replay = _replay_lookup(conn, cur, candidate)
                if replay is not None:
                    _log(candidate, replay)
                    return replay
                raise PublishFailed("duplicate_without_receipt") from None
            if code == ER_LOCK_DEADLOCK and attempt < MAX_ATTEMPTS - 1:
                logger.info("snapshot publish deadlock: retrying")
                continue
            if isinstance(exc, _db_error_types()):
                raise PublishFailed(
                    f"database error: {type(exc).__name__} errno={code}"
                ) from None
            raise
        _log(candidate, result)
        return result
    raise PublishFailed("retries_exhausted")  # pragma: no cover


def _log(c: SnapshotCandidate, r: PublishResult) -> None:
    logger.info(
        "snapshot %s %s: rows=%d generation_no=%s receipt=%s",
        c.resource,
        r.outcome,
        r.row_count,
        r.generation_no,
        r.receipt_id,
    )


def connect_publisher(
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> Any:
    """Open a ``pdp_publisher`` connection from ``PDP_PUBLISHER_DB_*`` only.

    Refuses the live FMP schemas and the source mirror by name; never reads
    ``DB_*``/``MYSQL_*`` or ``user_settings``.
    """
    if database in REFUSED_DATABASES:
        raise PublishRefused("refused_database")
    conn = connect(database, env_prefix=ENV_PREFIX)
    autocommit = getattr(conn, "autocommit", None)
    if callable(autocommit):
        autocommit(False)
    return conn
