"""Activity publisher with same-source correction lineage (FS-029, #1570).

Takes one batch of reconciled, owner-approved activity revisions for one canonical
account and one source and publishes it into ``openbb_portfolio`` (``activities``,
``activity_revisions``, ``activity_source_links``) as one InnoDB transaction
(PRD 11.2, 13.4, 13.7; FR-029, FR-031, FR-035; data-model 3.6 and 3.11).

* **Lineage** = the same-source identity ``lineage_key`` (the
  ``activity_source_links.source_key``, e.g. ``snaptrade:<binding>:<acct>:<identity>``).
  It must start with the candidate's ``source_kind``: a correction can only come
  from the source that created the activity. Cross-source matching stays with
  reconciliation (FS-027) and never merges lineages here.
* **One effective revision per activity**: ``activities.effective_revision_id``
  names it. A new lineage inserts the activity with its first revision already
  effective. A correction appends revision ``n+1`` (``supersedes_revision_id`` =
  the effective one) and moves the pointer with a compare-and-set
  ``UPDATE ... WHERE effective_revision_id = <old>``. A cancellation is a
  correction whose revision has ``lifecycle='cancelled'``; the activity's status
  becomes ``rejected`` (not counted) and nothing is erased. A later active
  correction reinstates it. Revisions and links are append-only evidence.
* **Optimistic lineage check**: a correction names the content hash of the
  revision it corrects (``supersedes_content_sha256``). If that is not the
  effective revision (an older or racing correction), the batch is refused
  (``stale_correction``), so the pointer never moves backwards. A row whose
  content equals the effective revision is a replay of that row and writes
  nothing (``unchanged``). Header fields (class, dates, instrument) are not
  updatable by the publisher: a correction that changes them **supersedes** the
  activity (#1607, below).
* **Header corrections supersede (#1607, owner decision G2).** A row that
  changes the header must say so (``header_change=True``, part of its
  :meth:`ActivityCandidate.revision_ref`); an undeclared change is refused
  (``header_change_undeclared``) and a declared one without a change too
  (``header_change_mismatch``). Its approval must be the **owner's**
  (``supersession_needs_owner``; the decision persister never writes an
  automatic approval for it, it reports ``owner_pending``). In the same
  transaction the publisher inserts a NEW activity with the corrected header
  and its revision 1 (same lineage key, ``supersedes_revision_id`` NULL: the
  cross-activity link is not a revision link), appends a publisher-written
  retiring revision to the OLD activity (its effective content with
  ``lifecycle='cancelled'``), moves the old pointer there with status
  ``superseded``, and records ``activity_supersessions`` (old, new, retiring
  revision, generation). Headers, the ``(trade_date, id)`` keyset and revisions
  stay immutable. The lineage lookup skips superseded activities, so it always
  resolves the live head of the chain.
* **Never publishes** held, unapproved, staged-only, flagged or unclassified
  rows. Every row needs an ``accepted`` ``reconciliation_decisions`` row naming
  exactly :meth:`ActivityCandidate.revision_ref` (content + lineage + predecessor),
  so an approval of one revision cannot publish a different correction, and a
  ``deferred`` (held) or ``rejected`` decision refuses the whole batch. The one
  exception is FS-027's record of a source cancellation (``rejected`` with
  ``discrepancy_class='cancelled_at_source'``): it approves a ``cancelled``
  revision only, never an active one. The publisher never writes decisions.
* **Exactly once**: ``UNIQUE(owner_id, target, candidate_sha256)`` on receipts
  (target ``activities``). The batch identity covers owner, account, source,
  adapter and normalizer versions and every row's revision ref, not
  ``observed_at`` or row order. A retry after a crash either finds nothing
  (InnoDB rolled back) and publishes, or finds the receipt and returns
  ``already_published`` without writing. A racing duplicate fails on that key and
  resolves to a replay; a different batch racing for the first generation row
  is retried.
* **One logical commit (FR-035)**: receipt, publication checkpoint
  (``canonical_generations`` row for resource ``activities``, pointer flipped
  like a snapshot chain; its ``valid_as_of`` never moves backwards and is a
  publication checkpoint, not a completeness watermark), revisions, links, pointer moves, lineage and the
  default ``private_no_model`` class commit together or not at all. Publishers of
  one account serialize on that chain head (``FOR UPDATE``).
* **Policy epoch and approvals re-checked inside the transaction** with locking
  reads (``FOR SHARE``), exactly like the snapshot publisher (FS-028). Any hold or
  rejection naming the same ref refuses the batch (``approval_overridden``, #1606),
  so an owner decision recorded after the approval wins. An owner approval of a
  row must carry this batch's ``candidate_sha256`` as its ``owner_review_sha256``
  (``approval_hash_mismatch``, #1626), so a subset of a reviewed batch never
  publishes on its own.
* Runs as ``pdp_publisher`` with the grants the migrations already emit:
  SELECT/INSERT on facts, lineage, receipts and generations; column UPDATE
  ``(status, effective_revision_id)`` on ``activities`` and
  ``(effective_marker, superseded_at)`` on generations; SELECT on decisions and
  ``policy_epochs``, plus the FS-038 connector-fence columns; SELECT/INSERT and
  column UPDATE ``(in_force_to)`` on ``canonical_generation_intervals`` (#1643:
  the checkpoint's in-force interval is opened in the same transaction), and
  INSERT on ``activity_revision_lifecycles`` (#1683, ``migrate_activity_lifecycle``).
* **Revision lifecycle** (#1653 I1, #1683): every new revision gets one
  ``activity_revision_lifecycles`` row (``recorded_by='publisher'``) in the same
  transaction, written **after** the pointer compare-and-set, so a reader can
  tell a cancelled revision from an active one after a later correction. The
  table's ``BEFORE INSERT`` trigger accepts a publisher row only for a revision
  of the chain's newest generation that is its activity's effective revision,
  with ``cancelled`` iff the status this transaction set is ``rejected``.
* **Connector fence** (FS-038 #1579): a ``snaptrade`` candidate is refused when
  the binding is paused, disconnected or not ready, or its consent is revoked
  (shared with the snapshot publisher), or when the account has no open
  ``included`` link of that source kind (#1630).
* **Erasure fence** (FS-039 #1580, #1637; shared with the snapshot publisher):
  restore fence, erased binding and ledger tail anchor. It runs right after the
  chain lock and **before** the replay lookup, so a retry of a batch committed
  before an erasure, or against a tampered ledger, is refused rather than
  reported as ``already_published``; the duplicate-key replay path runs it too.

Money stays :class:`~decimal.Decimal`; nothing is rounded, quantized or coerced.
A value with more digits than its column is refused. Zero, null, absent and
unsupported stay distinct through the paired ``*_state`` columns (VSTATE).
Logs and exceptions carry codes, ids and counts only, never values, lineage keys
or descriptions.
"""

# Shares the private validation and session helpers of the sibling snapshot
# publisher (same package, same role) instead of duplicating them.
# pylint: disable=protected-access

from __future__ import annotations

import itertools
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from portfolio_utils.snaptrade_normalize.types import (
    FX_RATE,
    MONEY,
    PRICE,
    UNITS,
    Amount,
    FieldState,
)

from .. import intervals as _intervals
from ..reconciliation.types import CLASS_CANCELLED, canon_amount, sha256_json
from . import snapshots as _snap

logger = logging.getLogger(__name__)

PUBLISHER_VERSION = "portfolio-db-activity-publisher/1"
PORTFOLIO_DATABASE = _snap.PORTFOLIO_DATABASE
RESOURCE = "activities"
RECEIPT_TARGET = "activities"
PUBLISHABLE_SOURCES = _snap.PUBLISHABLE_SOURCES  # csv_legacy: importer only
LIFECYCLE_ACTIVE = "active"
LIFECYCLE_CANCELLED = "cancelled"
LIFECYCLES = (LIFECYCLE_ACTIVE, LIFECYCLE_CANCELLED)
TIME_PRECISIONS = ("date", "minute", "second", "subsecond")
UNCLASSIFIED = "unclassified"

STATUS_EFFECTIVE = "effective"
STATUS_REJECTED = "rejected"  # cancelled at source: kept, never counted
PUBLISHER_STATUSES = (STATUS_EFFECTIVE, STATUS_REJECTED)

OUTCOME_PUBLISHED = "published"
OUTCOME_REPLAYED = "already_published"

ROW_CREATED = "created"
ROW_CORRECTED = "corrected"
ROW_CANCELLED = "cancelled"
ROW_UNCHANGED = "unchanged"
ROW_ACTIONS = (ROW_CREATED, ROW_CORRECTED, ROW_CANCELLED, ROW_UNCHANGED)
# #1607: counted only when present, so older receipts keep their shape; one
# superseded row writes two revisions (the new activity's 1, the retiring one)
ROW_SUPERSEDED = "superseded"
_ROW_RETIRING = "retiring"  # the old activity's part of a supersession
STATUS_SUPERSEDED = "superseded"

FAULT_STAGES = (
    "locked",
    "checked",
    "receipt",
    "superseded",
    "generation",
    "activity",
    "revision",
    "link",
    "status",
    "lifecycle",
    "lineage",
    "before_commit",
)
# #1607: reached only by a supersession batch (after the retiring revision's
# pointer move, before its lifecycle row)
SUPERSESSION_FAULT_STAGES = ("supersession",)
MAX_ATTEMPTS = _snap.MAX_ATTEMPTS
ER_DUP_ENTRY = _snap.ER_DUP_ENTRY
ER_LOCK_DEADLOCK = _snap.ER_LOCK_DEADLOCK
_HEX64 = re.compile(r"[0-9a-f]{64}")

PublishError = _snap.PublishError
PublishRefused = _snap.PublishRefused
PublishFailed = _snap.PublishFailed
connect_publisher = _snap.connect_publisher
check_amount = _snap.check_amount

# ---- SQL (named so tests can assert order and locking) -----------------------

SQL_DATABASE = _snap.SQL_DATABASE
SQL_SQL_MODE = _snap.SQL_SQL_MODE
SQL_ISOLATION = _snap.SQL_ISOLATION
SESSION_SQL = _snap.SESSION_SQL
SQL_LOCK_CHAIN = _snap.SQL_LOCK_CHAIN
SQL_EPOCHS = _snap.SQL_EPOCHS
SQL_CONNECTOR_STATES = _snap.SQL_CONNECTOR_STATES
SQL_ACTIVE_CONSENT = _snap.SQL_ACTIVE_CONSENT
SQL_TOMBSTONES = _snap.SQL_TOMBSTONES
SQL_BINDING_IDS = _snap.SQL_BINDING_IDS
SQL_LEDGER_ANCHOR = _snap.SQL_LEDGER_ANCHOR
SQL_SOURCE_LINK_KINDS = _snap.SQL_SOURCE_LINK_KINDS
# discrepancy_class too: FS-027 records a source cancellation as a rejected,
# ``cancelled_at_source`` decision, which publishes a cancellation revision.
SQL_APPROVAL = (
    "SELECT outcome, candidate_ref, policy_epoch, discrepancy_class "
    "FROM reconciliation_decisions WHERE owner_id = %s AND id = %s FOR SHARE"
)
SQL_REF_DECISIONS = _snap.SQL_REF_DECISIONS
SQL_DECISION_POLICY = _snap.SQL_DECISION_POLICY  # #1578 open-policy check
SQL_POLICY_OPEN = _snap.SQL_POLICY_OPEN
SQL_OWNER_REVIEW = _snap.SQL_OWNER_REVIEW  # #1626 owner review binding
SQL_REPLAY_GENERATION = _snap.SQL_REPLAY_GENERATION
SQL_SUPERSEDE = _snap.SQL_SUPERSEDE
SQL_RECEIPT = (
    "SELECT id, status, record_counts FROM ingest_receipts WHERE owner_id = %s "
    "AND target = %s AND candidate_sha256 = %s FOR SHARE"
)
SUPERSESSION_TABLE = "activity_supersessions"  # #1607
SUPERSESSION_COLUMNS = (
    "old_activity_id",
    "new_activity_id",
    "retiring_revision_id",
    "generation_id",
)
# #1607: the live head of the lineage; a superseded activity keeps its links
SQL_LINEAGE_LINKS = (
    "SELECT l.activity_id FROM activity_source_links l WHERE l.owner_id = %s "  # noqa: S608
    "AND l.source_kind = %s AND l.source_key = %s AND l.link_state = 'primary' "
    f"AND NOT EXISTS (SELECT 1 FROM {SUPERSESSION_TABLE} s "
    "WHERE s.owner_id = l.owner_id AND s.old_activity_id = l.activity_id) "
    "FOR SHARE"
)
ACTIVITY_LOCK_COLUMNS = (
    "id",
    "account_id",
    "status",
    "effective_revision_id",
    "activity_class",
    "trade_date",
    "trade_at",
    "time_precision",
    "settle_date",
    "instrument_id",
)
SQL_LOCK_ACTIVITY = (
    f"SELECT {', '.join(ACTIVITY_LOCK_COLUMNS)} FROM activities "  # noqa: S608
    "WHERE owner_id = %s AND id = %s FOR UPDATE"
)
SQL_REVISIONS = (
    "SELECT id, revision_no, content_sha256 FROM activity_revisions "
    "WHERE owner_id = %s AND activity_id = %s ORDER BY revision_no FOR SHARE"
)
SQL_SET_EFFECTIVE = (
    "UPDATE activities SET status = %s, effective_revision_id = %s "
    "WHERE owner_id = %s AND id = %s AND effective_revision_id = %s"
)

_insert = _snap._insert

ACTIVITY_COLUMNS = (
    "id",
    "owner_id",
    "account_id",
    "activity_class",
    "trade_date",
    "trade_at",
    "time_precision",
    "settle_date",
    "instrument_id",
    "status",
    "effective_revision_id",
)
_REVISION_AMOUNTS = (
    ("units", UNITS),
    ("price", PRICE),
    ("amount", MONEY),
    ("fee", MONEY),
    ("commission", MONEY),
    ("accrued_interest", MONEY),
    ("fx_rate", FX_RATE),
)
REVISION_AMOUNTS = tuple(name for name, _ in _REVISION_AMOUNTS)
REVISION_COLUMNS = (
    "id",
    "owner_id",
    "activity_id",
    "revision_no",
    "valid_as_of",
    "observed_at",
    "original_type",
    *(c for name in REVISION_AMOUNTS for c in (name, f"{name}_state")),
    "currency",
    "description",
    "content_sha256",
    "supersedes_revision_id",
    "generation_id",
)
LINK_COLUMNS = (
    "owner_id",
    "activity_id",
    "revision_id",
    "source_kind",
    "source_key",
    "link_state",
    "decision_id",
)
RECEIPT_COLUMNS = _snap.RECEIPT_COLUMNS
GENERATION_COLUMNS = _snap.GENERATION_COLUMNS
LINEAGE_COLUMNS = _snap.LINEAGE_COLUMNS
PRIVACY_COLUMNS = _snap.PRIVACY_COLUMNS
SQL_INSERT_ACTIVITY = _insert("activities", ACTIVITY_COLUMNS)
SQL_INSERT_REVISION = _insert("activity_revisions", REVISION_COLUMNS)
SQL_INSERT_LINK = _insert("activity_source_links", LINK_COLUMNS)
# #1607: the retiring revision copies the effective revision's content
SQL_REVISION_CONTENT = (
    "SELECT valid_as_of, original_type, "  # noqa: S608
    + ", ".join(c for n in REVISION_AMOUNTS for c in (n, f"{n}_state"))
    + ", currency, description FROM activity_revisions "
    "WHERE owner_id = %s AND id = %s FOR SHARE"
)
# #1683: one lifecycle row per new revision, after the pointer compare-and-set
LIFECYCLE_TABLE = "activity_revision_lifecycles"
LIFECYCLE_COLUMNS = (
    "revision_id",
    "owner_id",
    "lifecycle",
    "recorded_by",
    "recorded_at",
)
RECORDED_BY_PUBLISHER = "publisher"
SQL_INSERT_LIFECYCLE = _insert(LIFECYCLE_TABLE, LIFECYCLE_COLUMNS)
SQL_INSERT_SUPERSESSION = _insert(
    SUPERSESSION_TABLE, ("owner_id", *SUPERSESSION_COLUMNS)
)
SQL_INSERT_RECEIPT = _snap.SQL_INSERT_RECEIPT
SQL_INSERT_GENERATION = _snap.SQL_INSERT_GENERATION
SQL_INSERT_LINEAGE = _snap.SQL_INSERT_LINEAGE
SQL_INSERT_PRIVACY = _snap.SQL_INSERT_PRIVACY

_db_ts = _snap._db_ts
_ABSENT = Amount(FieldState.ABSENT)


# ---- types -----------------------------------------------------------------------


def revision_content_sha256(  # pylint: disable=too-many-arguments
    *,
    version: str,
    header: tuple,
    valid_as_of: datetime,
    original_type: str,
    amounts: tuple[Amount, ...],
    currency: str,
    description: str | None,
    lifecycle: str,
) -> str:
    """``content_sha256`` of one revision (publisher and lifecycle backfill).

    ``header`` is :meth:`ActivityRevisionRow.header` (``trade_at`` UTC naive),
    ``amounts`` follow :data:`REVISION_AMOUNTS`. The lifecycle backfill
    (``migrate_activity_lifecycle``, #1683) recomputes it from the stored
    columns for every pinned ``version``, so it must stay a pure function of
    values the tables hold.
    """
    return sha256_json(
        {
            "v": version,
            "header": [
                None if v is None else (v.isoformat() if hasattr(v, "isoformat") else v)
                for v in header
            ],
            "valid_as_of": _db_ts(valid_as_of).isoformat(),
            "type": original_type,
            "amounts": [canon_amount(a) for a in amounts],
            "ccy": currency,
            "description": description,
            "lifecycle": lifecycle,
        }
    )


def signed_zero_variants(amounts: Sequence[Amount]) -> list[tuple[Amount, ...]]:
    """Every sign of each stored zero in ``amounts`` (#1683 A17, #1704).

    The publisher hashes ``Decimal('-0')`` as ``"-0"``, but MySQL stores and
    returns ``0``, so a hash recomputed from stored values tries both signs of
    each zero (``2**k`` tuples for ``k`` zeros; one when there is none). Used
    by the lifecycle backfill and the #1649 rebuild verifier. The stored hash
    itself is never changed: published revisions keep their ``content_sha256``.
    """
    options: list[tuple[Amount, ...]] = []
    for a in amounts:
        if a.value is not None and a.value == 0:
            options.append((a, Amount(a.state, abs(a.value).copy_negate())))
        else:
            options.append((a,))
    return list(itertools.product(*options))


@dataclass(frozen=True)
class ActivityRevisionRow:  # pylint: disable=too-many-instance-attributes
    """One approved activity revision (values, dates, key and text hidden from repr).

    ``supersedes_content_sha256`` is ``None`` for the first revision of a lineage
    and the :attr:`content_sha256` of the corrected revision otherwise.
    ``staged`` and ``review_flags`` carry the normalizer/reconciliation hold
    state: any of them refuses the batch. ``header_change`` declares a
    correction that changes the header (#1607): it supersedes the activity and
    needs the owner's approval.
    """

    lineage_key: str = field(repr=False)
    activity_class: str
    trade_date: date = field(repr=False)
    original_type: str = field(repr=False)
    currency: str
    valid_as_of: datetime
    trade_at: datetime | None = field(default=None, repr=False)
    time_precision: str = "date"
    settle_date: date | None = field(default=None, repr=False)
    instrument_id: str | None = field(default=None, repr=False)
    units: Amount = _ABSENT
    price: Amount = _ABSENT
    amount: Amount = _ABSENT
    fee: Amount = _ABSENT
    commission: Amount = _ABSENT
    accrued_interest: Amount = _ABSENT
    fx_rate: Amount = _ABSENT
    description: str | None = field(default=None, repr=False)
    lifecycle: str = LIFECYCLE_ACTIVE
    supersedes_content_sha256: str | None = field(default=None, repr=False)
    staged: bool = False
    review_flags: tuple[str, ...] = ()
    header_change: bool = False  # #1607: a declared header correction

    def header(self) -> tuple:
        """Activity header as stored (``trade_at`` as UTC naive)."""
        return (
            self.activity_class,
            self.trade_date,
            None if self.trade_at is None else _db_ts(self.trade_at),
            self.time_precision,
            self.settle_date,
            self.instrument_id,
        )

    @property
    def content_sha256(self) -> str:
        """Exact revision content (``activity_revisions.content_sha256``)."""
        return revision_content_sha256(
            version=PUBLISHER_VERSION,
            header=self.header(),
            valid_as_of=self.valid_as_of,
            original_type=self.original_type,
            amounts=tuple(getattr(self, n) for n in REVISION_AMOUNTS),
            currency=self.currency,
            description=self.description,
            lifecycle=self.lifecycle,
        )


@dataclass(frozen=True)
class ActivityCandidate:
    """A reconciled batch of activity revisions for one account and source."""

    owner_id: str
    account_id: str
    source_kind: str
    valid_as_of: datetime
    observed_at: datetime
    adapter_version: str
    normalizer_version: str
    source_ref: str
    policy_epoch: int
    rows: tuple[ActivityRevisionRow, ...] = ()

    def revision_ref(self, row: ActivityRevisionRow) -> str:
        """``reconciliation_decisions.candidate_ref`` the row's approval must name.

        A declared header change (#1607) adds ``"header_change": true``, so an
        approval of a plain correction can never approve a supersession; refs
        of other rows are unchanged.
        """
        body: dict[str, Any] = {
            "v": PUBLISHER_VERSION,
            "owner": self.owner_id,
            "account": self.account_id,
            "source": self.source_kind,
            "lineage": row.lineage_key,
            "content": row.content_sha256,
            "supersedes": row.supersedes_content_sha256,
        }
        if row.header_change:
            body["header_change"] = True
        return f"activity:{sha256_json(body)}"

    @property
    def candidate_sha256(self) -> str:
        """Batch identity (row-order and ``observed_at`` independent)."""
        return sha256_json(
            {
                "v": PUBLISHER_VERSION,
                "owner": self.owner_id,
                "account": self.account_id,
                "source": self.source_kind,
                "as_of": _db_ts(self.valid_as_of).isoformat(),
                "adapter": self.adapter_version,
                "normalizer": self.normalizer_version,
                "rows": sorted(self.revision_ref(r) for r in self.rows),
            }
        )


@dataclass(frozen=True)
class ActivityPublishResult:
    """Ids and counts of one publish call (no values)."""

    outcome: str
    receipt_id: str
    receipt_status: str
    generation_id: str | None
    generation_no: int | None
    superseded_generation_id: str | None
    counts: dict[str, int]


# ---- validation (pure, before any SQL) ------------------------------------------


def _check_date(value: Any, *, optional: bool = False) -> None:
    if value is None and optional:
        return
    if isinstance(value, datetime) or not isinstance(value, date):
        raise PublishRefused("invalid_date")


def _check_aware(value: Any) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise PublishRefused("naive_timestamp")


def _check_nonempty(value: Any, limit: int) -> None:
    _snap._check_text(value, limit)
    if not value:
        raise PublishRefused("invalid_text")


def _check_row(  # noqa: PLR0912  # pylint: disable=too-many-branches
    c: ActivityCandidate, r: Any
) -> None:
    if not isinstance(r, ActivityRevisionRow):
        raise PublishRefused("invalid_row")
    if r.staged:
        raise PublishRefused("staged_record")
    if r.review_flags:
        raise PublishRefused("flagged_record")
    _check_nonempty(r.lineage_key, 200)
    if not r.lineage_key.startswith(f"{c.source_kind}:"):
        raise PublishRefused("lineage_source_mismatch")
    _check_nonempty(r.activity_class, 32)
    if r.activity_class == UNCLASSIFIED:
        raise PublishRefused("unclassified_activity")
    if r.lifecycle not in LIFECYCLES:
        raise PublishRefused("invalid_enum")
    if r.supersedes_content_sha256 is not None and not (
        isinstance(r.supersedes_content_sha256, str)
        and _HEX64.fullmatch(r.supersedes_content_sha256)
    ):
        raise PublishRefused("invalid_hash")
    if r.lifecycle == LIFECYCLE_CANCELLED and r.supersedes_content_sha256 is None:
        raise PublishRefused("cancellation_without_predecessor")
    if r.header_change is not False and r.header_change is not True:
        raise PublishRefused("invalid_row")
    if r.header_change and (
        r.supersedes_content_sha256 is None or r.lifecycle != LIFECYCLE_ACTIVE
    ):
        raise PublishRefused("invalid_header_change")
    _check_date(r.trade_date)
    _check_date(r.settle_date, optional=True)
    if r.time_precision not in TIME_PRECISIONS:
        raise PublishRefused("invalid_time_precision")
    if r.trade_at is not None:
        _check_aware(r.trade_at)
    if (r.time_precision == "date") != (r.trade_at is None):
        raise PublishRefused("invalid_time_precision")  # date-only stays date-only
    if r.instrument_id is not None:
        _snap._check_id(r.instrument_id)
    _check_nonempty(r.original_type, 64)
    _snap._check_currency(r.currency)
    _check_aware(r.valid_as_of)
    for name, spec in _REVISION_AMOUNTS:
        check_amount(getattr(r, name), spec)
    _snap._check_text(r.description, 255, optional=True)


def validate_candidate(c: ActivityCandidate) -> None:
    """Refuse (with a code) anything the publisher must not write."""
    if c.source_kind not in PUBLISHABLE_SOURCES:
        raise PublishRefused("unsupported_source_kind")
    _snap._check_id(c.owner_id)
    _snap._check_id(c.account_id)
    _check_aware(c.valid_as_of)
    _check_aware(c.observed_at)
    _snap._check_text(c.adapter_version, 32)
    _snap._check_text(c.normalizer_version, 32)
    _snap._check_text(c.source_ref, 200)
    epoch = c.policy_epoch
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
        raise PublishRefused("invalid_epoch")
    if not isinstance(c.rows, tuple) or not c.rows:
        raise PublishRefused("empty_candidate")
    for r in c.rows:
        _check_row(c, r)
    if len({r.lineage_key for r in c.rows}) != len(c.rows):
        raise PublishRefused("duplicate_lineage_key")


def _check_approvals(c: ActivityCandidate, approvals: Mapping[str, str]) -> None:
    for r in c.rows:
        ref = approvals.get(r.lineage_key) if isinstance(approvals, Mapping) else None
        if not ref:
            raise PublishRefused("approval_missing")
        _snap._check_id(ref)


# ---- database flow -------------------------------------------------------------


@dataclass
class _Plan:  # pylint: disable=too-many-instance-attributes
    row: ActivityRevisionRow
    action: str
    approval_ref: str
    activity_id: str
    revision_id: str | None = None
    revision_no: int = 1
    previous_revision_id: str | None = None
    retiring: _Plan | None = None  # #1607: the old activity's part


def _counts(plans: list[_Plan]) -> dict[str, int]:
    out = {"rows": len(plans), **{a: 0 for a in ROW_ACTIONS}}
    for p in plans:
        out[p.action] = out.get(p.action, 0) + 1
    return out


def _load_counts(raw: Any) -> dict[str, int]:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode()
    data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    return {str(k): int(v) for k, v in data.items()}


def _replay_result(cur: Any, owner: str, receipt: tuple) -> ActivityPublishResult:
    receipt_id, status, raw = receipt[0], receipt[1], receipt[2]
    cur.execute(SQL_REPLAY_GENERATION, (owner, receipt_id))
    gen = cur.fetchone()
    return ActivityPublishResult(
        outcome=OUTCOME_REPLAYED,
        receipt_id=receipt_id,
        receipt_status=status,
        generation_id=gen[0] if gen else None,
        generation_no=int(gen[1]) if gen else None,
        superseded_generation_id=None,
        counts=_load_counts(raw),
    )


def _replay_lookup(conn: Any, cur: Any, c: ActivityCandidate):
    cur.execute(SQL_ISOLATION)
    conn.begin()
    try:
        # #1637: an erasure fence refusal wins over a replayed success
        _snap._check_source_erasure(cur, c.owner_id, c.source_kind)
        cur.execute(SQL_RECEIPT, (c.owner_id, RECEIPT_TARGET, c.candidate_sha256))
        row = cur.fetchone()
        return _replay_result(cur, c.owner_id, row) if row else None
    finally:
        _snap._rollback(conn)


def _check_approval(
    cur: Any, c: ActivityCandidate, r: ActivityRevisionRow, ref: str, epoch: int
) -> None:
    cur.execute(SQL_APPROVAL, (c.owner_id, ref))
    found = cur.fetchone()
    if found is None:
        raise PublishRefused("approval_missing")
    outcome, candidate_ref, decision_epoch, discrepancy_class = found
    cancels = r.lifecycle == LIFECYCLE_CANCELLED
    if outcome == "accepted":
        if discrepancy_class == CLASS_CANCELLED and not cancels:
            raise PublishRefused("approval_not_accepted")
    elif not (
        outcome == "rejected" and discrepancy_class == CLASS_CANCELLED and cancels
    ):
        # held (deferred), owner_rejected, or a rejection of an active revision
        raise PublishRefused("approval_not_accepted")
    if candidate_ref != c.revision_ref(r):
        raise PublishRefused("approval_mismatch")
    if int(decision_epoch) != epoch:
        raise PublishRefused("policy_epoch_changed")
    # Any hold or rejection naming the same ref wins over the approval (#1606),
    # including one recorded after it. Automatic rows give way to the owner's own
    # acceptance and, for a cancelled revision, the engine's source-cancellation
    # record is tolerated; an owner rejection always wins, and an owner hold
    # wins unless the owner released it for this batch hash (#1626).
    cur.execute(SQL_REF_DECISIONS, (c.owner_id, candidate_ref))

    def cancel_record(row: tuple) -> bool:
        return cancels and row[1] == "rejected" and row[3] == CLASS_CANCELLED

    if _snap.blocking_decisions(cur.fetchall(), ref, cancel_record, c.candidate_sha256):
        raise PublishRefused("approval_overridden")


def _stored_header(a: tuple) -> tuple:
    rec = dict(zip(ACTIVITY_LOCK_COLUMNS, a))
    trade_at = rec["trade_at"]
    if isinstance(trade_at, datetime):
        trade_at = _db_ts(trade_at)
    return (
        rec["activity_class"],
        rec["trade_date"],
        trade_at,
        rec["time_precision"],
        rec["settle_date"],
        rec["instrument_id"],
    )


def _plan_row(
    cur: Any, c: ActivityCandidate, r: ActivityRevisionRow, ref: str
) -> _Plan:
    owner = c.owner_id
    cur.execute(SQL_LINEAGE_LINKS, (owner, c.source_kind, r.lineage_key))
    ids = {x[0] for x in cur.fetchall()}
    if len(ids) > 1:
        raise PublishFailed("lineage_ambiguous")
    if not ids:
        if r.supersedes_content_sha256 is not None:
            raise PublishRefused("predecessor_not_found")
        return _Plan(r, ROW_CREATED, ref, str(uuid.uuid4()), str(uuid.uuid4()))
    activity_id = ids.pop()
    cur.execute(SQL_LOCK_ACTIVITY, (owner, activity_id))
    a = cur.fetchone()
    if a is None:
        raise PublishFailed("lineage_corrupt")
    if a[1] != c.account_id:
        raise PublishRefused("lineage_account_mismatch")
    if a[2] not in PUBLISHER_STATUSES:
        raise PublishRefused("lineage_not_publishable")
    cur.execute(SQL_REVISIONS, (owner, activity_id))
    revs = cur.fetchall()
    effective = [x for x in revs if x[0] == a[3]]
    if len(effective) != 1:
        raise PublishFailed("lineage_corrupt")
    eff_id, _eff_no, eff_sha = effective[0]
    if r.content_sha256 == eff_sha:
        return _Plan(r, ROW_UNCHANGED, ref, activity_id)
    if r.supersedes_content_sha256 != eff_sha:
        raise PublishRefused("stale_correction")
    old_header = _stored_header(a)
    next_no = max(int(x[1]) for x in revs) + 1
    if (r.header() != old_header) != r.header_change:
        raise PublishRefused(
            "header_change_mismatch" if r.header_change else "header_change_undeclared"
        )
    if r.header_change:
        return _plan_supersession(cur, c, r, ref, (activity_id, eff_id, next_no), a)
    action = ROW_CANCELLED if r.lifecycle == LIFECYCLE_CANCELLED else ROW_CORRECTED
    return _Plan(r, action, ref, activity_id, str(uuid.uuid4()), next_no, eff_id)


def _plan_supersession(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    cur: Any,
    c: ActivityCandidate,
    r: ActivityRevisionRow,
    ref: str,
    old: tuple[str, str, int],
    a: tuple,
) -> _Plan:
    """Plan the new activity (revision 1) and the old one's retiring revision."""
    owner = c.owner_id
    old_id, eff_id, next_no = old
    # G2 item 2: a header change is never published on an automatic approval
    cur.execute(SQL_DECISION_POLICY, (owner, ref))
    decided = cur.fetchone()
    if decided is None or decided[0] != "owner":
        raise PublishRefused("supersession_needs_owner")
    cur.execute(SQL_REVISION_CONTENT, (owner, eff_id))
    stored = cur.fetchone()
    if stored is None:
        raise PublishFailed("lineage_corrupt")
    n = len(REVISION_AMOUNTS)
    amounts = {
        name: Amount(FieldState(stored[2 + 2 * i + 1]), stored[2 + 2 * i])
        for i, name in enumerate(REVISION_AMOUNTS)
    }
    header = dict(zip(ACTIVITY_LOCK_COLUMNS, a))
    retiring_row = ActivityRevisionRow(
        lineage_key=r.lineage_key,
        activity_class=header["activity_class"],
        trade_date=header["trade_date"],
        original_type=stored[1],
        currency=stored[2 + 2 * n],
        valid_as_of=r.valid_as_of,
        trade_at=(
            None
            if header["trade_at"] is None
            else header["trade_at"].replace(tzinfo=timezone.utc)
        ),
        time_precision=header["time_precision"],
        settle_date=header["settle_date"],
        instrument_id=header["instrument_id"],
        description=stored[3 + 2 * n],
        lifecycle=LIFECYCLE_CANCELLED,
        **amounts,
    )
    retiring = _Plan(
        retiring_row, _ROW_RETIRING, ref, old_id, str(uuid.uuid4()), next_no, eff_id
    )
    return _Plan(
        r,
        ROW_SUPERSEDED,
        ref,
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        retiring=retiring,
    )


def _revision_params(
    c: ActivityCandidate, p: _Plan, observed: datetime, generation_id: str
) -> tuple:
    r = p.row
    amounts: list[Any] = []
    for name in REVISION_AMOUNTS:
        amount: Amount = getattr(r, name)
        amounts += [amount.value, amount.state.value]
    return (
        p.revision_id,
        c.owner_id,
        p.activity_id,
        p.revision_no,
        _db_ts(r.valid_as_of),
        observed,
        r.original_type,
        *amounts,
        r.currency,
        r.description,
        r.content_sha256,
        p.previous_revision_id,
        generation_id,
    )


def _noop(_stage: str) -> None:
    return None


def _write_row(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    cur: Any,
    c: ActivityCandidate,
    p: _Plan,
    observed: datetime,
    generation_id: str,
    fault: Callable[[str], None],
    stamp: datetime,
    before_lifecycle: Callable[[], None] | None = None,
) -> None:
    owner, r = c.owner_id, p.row
    if p.action in (ROW_CREATED, ROW_SUPERSEDED):
        trade_at = None if r.trade_at is None else _db_ts(r.trade_at)
        cur.execute(
            SQL_INSERT_ACTIVITY,
            (
                p.activity_id,
                owner,
                c.account_id,
                r.activity_class,
                r.trade_date,
                trade_at,
                r.time_precision,
                r.settle_date,
                r.instrument_id,
                STATUS_EFFECTIVE,
                p.revision_id,
            ),
        )
        fault("activity")
    cur.execute(SQL_INSERT_REVISION, _revision_params(c, p, observed, generation_id))
    fault("revision")
    cur.execute(
        SQL_INSERT_LINK,
        (
            owner,
            p.activity_id,
            p.revision_id,
            c.source_kind,
            r.lineage_key,
            "primary",
            p.approval_ref,
        ),
    )
    fault("link")
    if p.action not in (ROW_CREATED, ROW_SUPERSEDED):
        status = {
            ROW_CANCELLED: STATUS_REJECTED,
            _ROW_RETIRING: STATUS_SUPERSEDED,
        }.get(p.action, STATUS_EFFECTIVE)
        cur.execute(
            SQL_SET_EFFECTIVE,
            (status, p.revision_id, owner, p.activity_id, p.previous_revision_id),
        )
        if cur.rowcount != 1:
            raise PublishFailed("effective_revision_moved")
        fault("status")
    if before_lifecycle is not None:
        before_lifecycle()
    # #1683: after the pointer compare-and-set (a created activity points at
    # its revision 1 from its insert); the table's trigger checks both
    cur.execute(
        SQL_INSERT_LIFECYCLE,
        (p.revision_id, owner, r.lifecycle, RECORDED_BY_PUBLISHER, stamp),
    )
    fault("lifecycle")


def _write_supersession(
    cur: Any,
    c: ActivityCandidate,
    p: _Plan,
    when: tuple[datetime, str, datetime],
    fault: Callable[[str], None],
) -> None:
    """Retire the old activity and link it to its successor (#1607).

    Order: retiring revision, its link, pointer compare-and-set with status
    ``superseded``, the ``activity_supersessions`` row, then its lifecycle row
    (the #1607 v2 lifecycle trigger admits ``superseded`` only for the
    retiring revision of a recorded supersession).
    """
    observed, generation_id, stamp = when
    old = p.retiring
    assert old is not None  # noqa: S101  # nosec B101

    def link() -> None:
        assert old is not None  # noqa: S101  # nosec B101
        cur.execute(
            SQL_INSERT_SUPERSESSION,
            (
                c.owner_id,
                old.activity_id,
                p.activity_id,
                old.revision_id,
                generation_id,
            ),
        )
        fault("supersession")

    _write_row(cur, c, old, observed, generation_id, fault, stamp, link)


def _publish_txn(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
    conn: Any,
    cur: Any,
    c: ActivityCandidate,
    approvals: Mapping[str, str],
    now: Callable[[], datetime],
    fault: Callable[[str], None],
) -> ActivityPublishResult:
    owner = c.owner_id
    sha = c.candidate_sha256
    # 1. serialize publishers of this account on its activity checkpoint chain
    cur.execute(SQL_LOCK_CHAIN, (owner, c.account_id, RESOURCE))
    head = cur.fetchone()
    fault("locked")
    # 2. erasure fence BEFORE the replay (#1637): a retry after an erasure, a
    #    restore or a tampered ledger is refused, never reported as replayed
    _snap._check_source_erasure(cur, owner, c.source_kind)
    # 3. replay: already committed (crash after commit, retry, duplicate worker)
    cur.execute(SQL_RECEIPT, (owner, RECEIPT_TARGET, sha))
    receipt = cur.fetchone()
    if receipt is not None:
        result = _replay_result(cur, owner, receipt)
        conn.rollback()
        return result
    # 4. policy epoch, per-row approval and lineage, under locks, before any write
    epoch = _snap._current_epoch(cur, owner)
    if epoch != c.policy_epoch:
        raise PublishRefused("policy_epoch_changed")
    # FS-038 connector fence: paused / disconnected / revoked never publishes
    _snap._check_connector_fence(cur, owner, c.source_kind, now(), erasure=False)
    _snap._check_source_link(cur, owner, c.account_id, c.source_kind)
    plans: list[_Plan] = []
    for r in c.rows:
        ref = approvals[r.lineage_key]
        _check_approval(cur, c, r, ref, epoch)
        _snap.check_owner_review(cur, owner, ref, sha)
        _snap.check_auto_policy_open(cur, owner, ref)
        plans.append(_plan_row(cur, c, r, ref))
    fault("checked")
    stamp = _db_ts(now())
    observed = _db_ts(c.observed_at)
    counts = _counts(plans)
    # 5. receipt, then the checkpoint generation (revisions reference it)
    receipt_id = str(uuid.uuid4())
    cur.execute(
        SQL_INSERT_RECEIPT,
        (
            receipt_id,
            owner,
            sha,
            c.source_kind,
            RECEIPT_TARGET,
            None,  # approvals are per revision (activity_source_links.decision_id)
            epoch,
            json.dumps(counts, sort_keys=True),
            "committed",
            stamp,
        ),
    )
    fault("receipt")
    superseded = None
    if head is not None and head[2] == 1:
        cur.execute(SQL_SUPERSEDE, (stamp, owner, head[0]))
        if cur.rowcount != 1:
            raise PublishFailed("effective_pointer_moved")
        superseded = head[0]
        fault("superseded")
    generation_id = str(uuid.uuid4())
    generation_no = int(head[1]) + 1 if head is not None else 1
    # the checkpoint's as-of never moves backwards (FR-032): an older batch
    # published late keeps the effective checkpoint's as-of
    as_of = _db_ts(c.valid_as_of)
    if head is not None and head[2] == 1 and head[3] > as_of:
        as_of = head[3]
    cur.execute(
        SQL_INSERT_GENERATION,
        (
            generation_id,
            owner,
            c.account_id,
            RESOURCE,
            generation_no,
            None,
            receipt_id,
            as_of,
            stamp,
            1,
        ),
    )
    # #1643: the chain's in-force history, same transaction
    _intervals.move(
        cur,
        (owner, c.account_id, RESOURCE),
        stamp,
        "publish",
        (generation_id, generation_no),
        PublishFailed,
    )
    fault("generation")
    # 6. facts: new activities, appended revisions, links, pointer moves
    written = [p for p in plans if p.action != ROW_UNCHANGED]
    for p in written:
        _write_row(cur, c, p, observed, generation_id, fault, stamp)
        if p.retiring is not None:
            _write_supersession(cur, c, p, (observed, generation_id, stamp), fault)
    # 7. lineage and the default AI-exclusion class (D5, PRD 15.3)
    tag = json.dumps({"source_kind": c.source_kind})
    for p in [*written, *(p.retiring for p in written if p.retiring is not None)]:
        cur.execute(
            SQL_INSERT_LINEAGE,
            (
                owner,
                "activity_revisions",
                p.revision_id,
                c.source_kind,
                c.source_ref,
                c.normalizer_version,
                receipt_id,
            ),
        )
        subjects: list[tuple[str, str | None]] = [("activity_revisions", p.revision_id)]
        if p.action in (ROW_CREATED, ROW_SUPERSEDED):
            subjects.insert(0, ("activities", p.activity_id))
        for table, subject in subjects:
            cur.execute(
                SQL_INSERT_PRIVACY,
                (owner, table, subject, "private_no_model", tag, stamp),
            )
    fault("lineage")
    fault("before_commit")
    conn.commit()
    return ActivityPublishResult(
        outcome=OUTCOME_PUBLISHED,
        receipt_id=receipt_id,
        receipt_status="committed",
        generation_id=generation_id,
        generation_no=generation_no,
        superseded_generation_id=superseded,
        counts=counts,
    )


def publish_activities(  # pylint: disable=too-many-arguments
    conn: Any,
    candidate: ActivityCandidate,
    *,
    approvals: Mapping[str, str],
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _snap._utcnow,
    fault: Callable[[str], None] | None = None,
) -> ActivityPublishResult:
    """Publish ``candidate`` in one transaction; see the module docstring.

    ``conn`` is a DB-API connection for ``pdp_publisher`` (see
    :func:`connect_publisher`). ``approvals`` maps each row's ``lineage_key`` to
    the accepted ``reconciliation_decisions.id`` naming
    :meth:`ActivityCandidate.revision_ref` for that row. ``fault`` is a test hook
    called at each of :data:`FAULT_STAGES`. Raises :class:`PublishRefused`
    (nothing written) or :class:`PublishFailed` (rolled back; retry is safe and
    exactly-once).
    """
    validate_candidate(candidate)
    _check_approvals(candidate, approvals)
    hook = fault or _noop
    cur = conn.cursor()
    _snap._check_session(cur, database)
    for attempt in range(MAX_ATTEMPTS):
        cur.execute(SQL_ISOLATION)
        conn.begin()
        try:
            result = _publish_txn(conn, cur, candidate, approvals, now, hook)
        except PublishRefused as exc:
            _snap._rollback(conn)
            logger.info("activity publish refused: %s", exc.code)
            raise
        except BaseException as exc:
            _snap._rollback(conn)
            code = _snap._errno(exc)
            if code == ER_DUP_ENTRY:
                replay = _replay_lookup(conn, cur, candidate)
                if replay is not None:
                    _log(replay)
                    return replay
                if attempt < MAX_ATTEMPTS - 1:
                    logger.info("activity publish duplicate key: retrying")
                    continue
                raise PublishFailed("duplicate_without_receipt") from None
            if code == ER_LOCK_DEADLOCK and attempt < MAX_ATTEMPTS - 1:
                logger.info("activity publish deadlock: retrying")
                continue
            if isinstance(exc, _snap._db_error_types()):
                raise PublishFailed(
                    f"database error: {type(exc).__name__} errno={code}"
                ) from None
            raise
        _log(result)
        return result
    raise PublishFailed("retries_exhausted")  # pragma: no cover


def _log(r: ActivityPublishResult) -> None:
    logger.info(
        "activities %s: %s generation_no=%s receipt=%s",
        r.outcome,
        " ".join(f"{k}={v}" for k, v in sorted(r.counts.items())),
        r.generation_no,
        r.receipt_id,
    )
