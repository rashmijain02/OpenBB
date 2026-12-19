"""Read-only rebuild verifier for accepted canonical generations (SC-017, #1649).

Given one owner, account, resource and generation (id or number), it rebuilds the
generation's canonical content from retained evidence and compares it with the
stored receipt and hashes. It never writes: every statement is a ``SELECT`` inside
one ``START TRANSACTION READ ONLY, WITH CONSISTENT SNAPSHOT`` that is rolled back.

What is rebuilt, and from what (PRD 13.7, FR-059, data-model 3.5, 3.6, 3.11):

* **Canonical evidence** (positions, balances): the generation's snapshot header
  and child rows become a :class:`~.publish.snapshots.SnapshotCandidate` again,
  and the publisher's own :attr:`~.publish.snapshots.SnapshotCandidate.candidate_sha256`
  (no second copy of the normalization or the hash) must equal the snapshot's
  hash, the receipt's hash, the accepted decision's ``candidate_ref`` and, for an
  owner approval, its ``owner_review_sha256`` (#1626). Row counts (header,
  receipt ``record_counts``, child rows), receipt target/source/status, the
  generation's as-of and the snapshot's lineage row are compared too.
* **Mirror evidence** (``source_kind='snaptrade'``, ``source_ref`` naming a mirror
  batch): the batch must exist, be complete, belong to the canonical account
  (an ``account_source_links`` row for its binding and remote account), carry the
  same adapter version and row count, and its typed rows (themselves rebuilt from
  payloads by AT-29) are projected onto canonical keys (instrument through
  ``instrument_source_aliases`` ``snaptrade:<remote id>``). Fields the mirror
  carries replace the stored values (positions: ``units``, ``price``,
  ``currency``, ``cash_equivalent`` and the cost basis whose semantics the mirror
  states; balances: ``amount``); fields it does not carry (market value, cash
  classification, sign convention, ...) are taken from the stored row and listed
  as ``carried_fields``. The rebuilt candidate is hashed with the publisher code
  and compared with the receipt. A fact tampered in a mirror-carried field makes
  the mirror rebuild differ; one tampered elsewhere makes the canonical rebuild
  differ, so either is a ``mismatch``.
* **Activities** (checkpoint generations): each revision written by the
  generation is rebuilt as an :class:`~.publish.activities.ActivityRevisionRow`
  and its publisher ``content_sha256`` must equal the stored one (the revision's
  lifecycle is not stored, so ``active`` then ``cancelled`` is tried). The batch
  hash is ``not_rebuildable``: unchanged rows of the batch write nothing and the
  adapter version is not stored. Mirror projection of transactions is not done.

Results: ``match``, ``match_without_mirror`` (every check that ran matched, but
the mirror rebuild was required and did not run: ``--no-mirror``, a SnapTrade
activity checkpoint, or a non-SnapTrade ``source_kind`` without a mirror batch on
an account that has a SnapTrade link in ``account_source_links``), ``mismatch``
(with the names of the differing parts and per-field counts),
``legacy_unverified`` (a ``csv_legacy`` generation, #1625: every check that can
run matched, but its snapshot hash is the importer's keyed hash and is
``not_rebuildable``; exit code 8, never a ``match``), ``evidence_missing``
(snapshot header, rows or mirror batch no longer retained, e.g. retention expiry),
``erased`` or ``not_found``. ``erased`` needs evidence scoped to the account and
the target: the generation's own receipt is marked
``erased``; or there is no generation row, the canonical account has a SnapTrade
link whose binding has an erasure tombstone, and a SnapTrade receipt of that
target is marked ``erased``. Receipts carry no account id and erasure deletes the
generation row, so even then a generation that never existed on that account
cannot be told apart from an erased one. Owner-level evidence alone (a tombstone
and an erased receipt, but no link from this account to an erased binding) gives
``not_found`` with ``erasure_possible: true``. Generation numbers are not stable
across an erasure (the publisher reuses ``head + 1``), so an erased generation is
best named by its id. Output carries ids, counts, states and 12-character hash
prefixes only: never amounts, symbols, instrument or account ids, lineage keys or
descriptions.

Limits (what a ``match`` does and does not prove):

* Only SnapTrade positions and balances are rebuilt from independent evidence
  (the mirror), and only for the fields the mirror carries.
* Fields the mirror does not carry (market value, cash classification, sign
  convention, cost basis of unknown semantics, ...) are checked only against the
  receipt hash. That hash is a plain SHA-256 over stored values, so a consistent
  edit that recomputes the snapshot, receipt and decision hashes passes.
* CSV and legacy generations get internal-consistency checks only. For
  ``csv_legacy`` that is: row counts, the receipt hash (the legacy publisher's
  hash of the snapshot id), no approval, the ``legacy_unverified`` label, the
  importer's adapter marker and the lineage row. A changed fact value in a
  legacy child row is not detected (no rebuildable hash covers it; the
  importer's hash is keyed and over the legacy source), which is why such a
  generation can only answer ``legacy_unverified``.
* Activities: revision hashes are self-hashes and the batch hash is not
  rebuildable, so deleting a revision while adjusting ``record_counts`` passes.
* Typed mirror rows are trusted, not re-derived from payloads here (AT-29 does
  that separately).
* ``source_ref`` (like ``observed_at`` and ``normalizer_version``) is not part of
  the publisher's hash; repointing it is caught only through the lineage row.
* "Is SnapTrade" rests on stored rows: deleting the account's
  ``account_source_links`` rows together with a ``source_kind`` flip and a
  repointed ``source_ref`` (same storage-level tampering as above) returns a
  plain ``match``.
* No production writer produces SnapTrade ``batch:`` source refs or SnapTrade
  instrument aliases yet, so on real data a SnapTrade positions generation
  currently ends as ``evidence_missing``.

The read-only transaction holds shared metadata locks on every table it read
until the rollback, so a long run can delay concurrent DDL or migrations.

Runs as a user holding all of ``pdp_reader`` and ``pdp_mirror_reader`` (which
include amount columns) plus the column ``SELECT`` grants of :func:`grants_sql`
(role ``pdp_generation_verifier``, privileges.md). Settings ``PDP_VERIFIER_DB_*`` only; never ``DB_*``/``MYSQL_*``.

The CLI is bound to the owner like ``connector_cli`` (#1646, #1696): ``--owner``
must equal ``IMPORT_WIZARD_OWNER_ID`` or it refuses (exit 2) before connecting.
"""

# T201: prints are the CLI output. S608: table names are module constants or the
# validated mirror schema. protected-access: reuses the publishers' row layouts.
# ruff: noqa: T201, S608
# pylint: disable=protected-access,too-many-lines

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from ._migrate import MIRROR_DATABASE, PORTFOLIO_DATABASE, default_connect
from .operator_auth import OWNER_ID_ENV, Refused, check_owner
from .publish import (
    activities as _act,
    legacy_generations as _legacy,
    snapshots as _snap,
)

logger = logging.getLogger(__name__)

VERIFIER_VERSION = "portfolio-db-rebuild-verifier/1"
ENV_PREFIX = "PDP_VERIFIER_DB_"
REFUSED_DATABASES = frozenset(
    {"openbb_fmp_cache_test", "openbb_fmp_cache", MIRROR_DATABASE}
)
SNAPSHOT_RESOURCES = _snap.RESOURCES
RESOURCES = (*SNAPSHOT_RESOURCES, _act.RESOURCE)
MIRROR_SOURCE = "snaptrade"
MIRROR_RESOURCE = {"positions": "positions_all", "balances": "balances_v2"}
HASH_PREFIX = 12

STATUS_MATCH = "match"
STATUS_MATCH_WITHOUT_MIRROR = "match_without_mirror"
STATUS_MISMATCH = "mismatch"
STATUS_EVIDENCE_MISSING = "evidence_missing"
STATUS_ERASED = "erased"
STATUS_NOT_FOUND = "not_found"
# #1625: a csv_legacy generation whose every check that can run matched. Never
# a ``match``: its content hash is not rebuildable (see the module docstring).
STATUS_LEGACY_UNVERIFIED = "legacy_unverified"
STATUSES = (
    STATUS_MATCH,
    STATUS_MATCH_WITHOUT_MIRROR,
    STATUS_MISMATCH,
    STATUS_EVIDENCE_MISSING,
    STATUS_ERASED,
    STATUS_NOT_FOUND,
    STATUS_LEGACY_UNVERIFIED,
)
# check outcomes
OK = "match"
BAD = "mismatch"
MISSING = "missing"
SKIPPED = "skipped"
NOT_REBUILDABLE = "not_rebuildable"
ERASED = "erased"
NOT_CHECKED = "not_checked"  # required (SnapTrade-linked) but did not run

EXIT_CODES = {
    STATUS_MATCH: 0,
    STATUS_MISMATCH: 3,
    STATUS_EVIDENCE_MISSING: 4,
    STATUS_ERASED: 5,
    STATUS_NOT_FOUND: 6,
    STATUS_MATCH_WITHOUT_MIRROR: 7,
    STATUS_LEGACY_UNVERIFIED: 8,
}

_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_BATCH_REF = re.compile(
    r"^(?:batch:)?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)

# ---- SQL (named so tests can dispatch on it and assert it never writes) --------

SQL_DATABASE = "SELECT DATABASE()"
SQL_BEGIN = "START TRANSACTION READ ONLY, WITH CONSISTENT SNAPSHOT"
_GENERATION = (
    "SELECT id, generation_no, snapshot_id, receipt_id, valid_as_of, "
    "effective_marker FROM canonical_generations WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s"
)
SQL_GENERATION_BY_ID = _GENERATION + " AND id = %s"
SQL_GENERATION_BY_NO = _GENERATION + " AND generation_no = %s"
# Erasure deletes the generation but keeps its SnapTrade receipts, marked
# ``erased`` (receipts carry no account id: per owner, target and source).
SQL_ERASED_RECEIPTS = (
    "SELECT id FROM ingest_receipts WHERE owner_id = %s AND target = %s "
    "AND source_kind = %s AND status = 'erased' LIMIT 1"
)
SQL_TOMBSTONES = "SELECT binding_id FROM erasure_tombstones WHERE owner_id = %s"
# SnapTrade bindings linked to the canonical account (any link state: erasure
# and disconnect keep the link rows).
SQL_SOURCE_BINDINGS = (
    "SELECT binding_id FROM account_source_links WHERE owner_id = %s "
    "AND account_id = %s AND source_kind = %s"
)
SQL_RECEIPT = (
    "SELECT id, candidate_sha256, source_kind, target, approval_ref, "
    "record_counts, status FROM ingest_receipts WHERE owner_id = %s AND id = %s"
)
SQL_SNAPSHOT = (
    "SELECT id, account_id, resource, source_kind, valid_as_of, observed_at, "
    "completeness, row_count, candidate_sha256, source_ref, adapter_version, "
    "normalizer_version FROM account_snapshots WHERE owner_id = %s AND id = %s"
)
_POSITION_READ = (
    "instrument_id",
    "position_discriminator",
    "row_kind",
    *(c for name, _ in _snap._POSITION_AMOUNTS for c in (name, f"{name}_state")),
    "currency",
    "cash_equivalent",
    "counted_in_cash",
    "acquired_date",
    "term",
    "share_source",
)
SQL_POSITIONS = (
    f"SELECT {', '.join(_POSITION_READ)} FROM position_snapshots "
    "WHERE owner_id = %s AND snapshot_id = %s"
)
_BALANCE_READ = ("component", "currency", "amount", "amount_state", "sign_convention")
SQL_BALANCES = (
    f"SELECT {', '.join(_BALANCE_READ)} FROM balances "
    "WHERE owner_id = %s AND snapshot_id = %s"
)
SQL_LINEAGE = (
    "SELECT source_kind, source_ref, normalizer_version, receipt_id "
    "FROM source_lineage WHERE owner_id = %s AND canonical_table = %s "
    "AND canonical_ref = %s"
)
SQL_DECISION = (
    "SELECT candidate_ref, outcome, decided_by, owner_review_sha256 "
    "FROM reconciliation_decisions WHERE owner_id = %s AND id = %s"
)
SQL_ACCOUNT_LINK = (
    "SELECT id FROM account_source_links WHERE owner_id = %s AND account_id = %s "
    "AND source_kind = %s AND binding_id = %s AND remote_account_id = %s"
)
SQL_ALIASES = (
    "SELECT source_key, instrument_id FROM instrument_source_aliases "
    "WHERE owner_id = %s AND source_kind = %s AND active_marker = 1"
)
_REVISION_READ = (
    "r.id",
    "r.valid_as_of",
    "r.original_type",
    *(f"r.{c}" for name in _act.REVISION_AMOUNTS for c in (name, f"{name}_state")),
    "r.currency",
    "r.description",
    "r.content_sha256",
    "a.activity_class",
    "a.trade_date",
    "a.trade_at",
    "a.time_precision",
    "a.settle_date",
    "a.instrument_id",
    "a.account_id",
)
SQL_REVISIONS = (
    f"SELECT {', '.join(_REVISION_READ)} FROM activity_revisions r "
    "JOIN activities a ON a.id = r.activity_id AND a.owner_id = r.owner_id "
    "WHERE r.owner_id = %s AND r.generation_id = %s"
)

# #1607: supersessions this checkpoint recorded (ids only)
SQL_SUPERSESSIONS = (
    "SELECT retiring_revision_id, new_activity_id FROM activity_supersessions "
    "WHERE owner_id = %s AND generation_id = %s"
)


def mirror_sql(schema: str) -> dict[str, str]:
    """Mirror statements, schema-qualified with a validated name."""
    if not _IDENT.fullmatch(schema):
        raise VerifyRefused("invalid_mirror_schema")
    m = f"`{schema}`"
    return {
        "batch": (
            "SELECT id, binding_id, remote_account_id, resource, completion_state, "
            "row_count, adapter_version, committed_at "
            f"FROM {m}.source_snapshot_batches WHERE id = %s"
        ),
        "positions": (
            "SELECT remote_instrument_id, position_discriminator, units, "
            "units_state, price, price_state, cost_basis_reported, "
            "cost_basis_reported_state, cost_basis_semantics, currency, "
            f"cash_equivalent FROM {m}.source_position_snapshots "
            "WHERE batch_id = %s"
        ),
        "balances": (
            "SELECT component, currency, amount, amount_state "
            f"FROM {m}.source_balance_snapshots WHERE batch_id = %s"
        ),
    }


READ_PREFIXES = ("SELECT ", "START TRANSACTION READ ONLY")


# ---- errors and results ---------------------------------------------------------


class VerifyError(RuntimeError):
    """Base error. The message is a code (or class name and errno), never a value."""


class VerifyRefused(VerifyError):
    """The request is invalid or the session is not the canonical schema."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class VerifyResult:  # pylint: disable=too-many-instance-attributes
    """Outcome of one verification: ids, counts, states and hash prefixes only."""

    status: str
    resource: str
    generation_id: str | None = None
    generation_no: int | None = None
    receipt_id: str | None = None
    snapshot_id: str | None = None
    source_kind: str | None = None
    rows: int | None = None
    checks: dict[str, str] = field(default_factory=dict)
    field_mismatches: dict[str, int] = field(default_factory=dict)
    hashes: dict[str, str | None] = field(default_factory=dict)
    mirror: dict[str, Any] = field(default_factory=dict)
    erasure_possible: bool = False
    legacy: dict[str, Any] = field(default_factory=dict)

    @property
    def mismatches(self) -> list[str]:
        """Names of the checks that did not match."""
        return sorted(k for k, v in self.checks.items() if v == BAD)

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready body (no amounts, symbols, account or instrument ids)."""
        return {
            "verifier": VERIFIER_VERSION,
            "status": self.status,
            "resource": self.resource,
            "generation_id": self.generation_id,
            "generation_no": self.generation_no,
            "receipt_id": self.receipt_id,
            "snapshot_id": self.snapshot_id,
            "source_kind": self.source_kind,
            "rows": self.rows,
            "checks": dict(sorted(self.checks.items())),
            "mismatches": self.mismatches,
            "field_mismatches": dict(sorted(self.field_mismatches.items())),
            "hashes": dict(sorted(self.hashes.items())),
            "mirror": dict(sorted(self.mirror.items())),
            "erasure_possible": self.erasure_possible,
            "legacy": dict(sorted(self.legacy.items())),
        }


def _prefix(sha: Any) -> str | None:
    return sha[:HASH_PREFIX] if isinstance(sha, str) else None


# ---- validation -------------------------------------------------------------------


def _check_id(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise VerifyRefused("invalid_id")
    try:
        uuid.UUID(value)
    except ValueError:
        raise VerifyRefused("invalid_id") from None
    return value


def _generation_key(generation: Any) -> tuple[str, Any]:
    """``("id", uuid)`` or ``("no", int)`` from a generation id or number."""
    if isinstance(generation, bool):
        raise VerifyRefused("invalid_generation")
    if isinstance(generation, int):
        if generation < 1:
            raise VerifyRefused("invalid_generation")
        return "no", generation
    if isinstance(generation, str) and generation.isdigit():
        return _generation_key(int(generation))
    try:
        return "id", _check_id(generation)
    except VerifyRefused:
        raise VerifyRefused("invalid_generation") from None


# ---- row decoding (DB values back into the publisher's types) ----------------------


def _amount(value: Any, state: Any) -> Amount:
    st = FieldState(state.decode() if isinstance(state, bytes) else state)
    if value is None:
        return Amount(st)
    return Amount(st, value if isinstance(value, Decimal) else Decimal(str(value)))


def _flag(value: Any) -> bool | None:
    return None if value is None else bool(int(value))


def _day(value: Any) -> date | None:
    if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
        return value
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(str(value))


def _position(row: Sequence[Any]) -> _snap.PositionRow:
    rec = dict(zip(_POSITION_READ, row))
    amounts = {
        name: _amount(rec[name], rec[f"{name}_state"])
        for name, _ in _snap._POSITION_AMOUNTS
    }
    return _snap.PositionRow(
        instrument_id=rec["instrument_id"],
        position_discriminator=rec["position_discriminator"],
        currency=rec["currency"],
        row_kind=rec["row_kind"],
        cash_equivalent=_flag(rec["cash_equivalent"]),
        counted_in_cash=rec["counted_in_cash"],
        acquired_date=_day(rec["acquired_date"]),
        term=rec["term"],
        share_source=rec["share_source"],
        **amounts,
    )


def _balance(row: Sequence[Any]) -> _snap.BalanceRow:
    rec = dict(zip(_BALANCE_READ, row))
    return _snap.BalanceRow(
        component=rec["component"],
        currency=rec["currency"],
        amount=_amount(rec["amount"], rec["amount_state"]),
        sign_convention=rec["sign_convention"],
    )


def _counts(raw: Any) -> dict[str, int]:
    try:
        return _act._load_counts(raw)
    except (TypeError, ValueError):
        return {}


# ---- the verification ---------------------------------------------------------------


class _Run:
    """One verification inside one read-only transaction."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        cur: Any,
        owner_id: str,
        account_id: str,
        resource: str,
        *,
        mirror_schema: str | None,
    ) -> None:
        self.cur = cur
        self.owner = owner_id
        self.account = account_id
        self.resource = resource
        self.mirror_schema = mirror_schema
        self.result = VerifyResult(status=STATUS_MATCH, resource=resource)
        self._bindings: set[Any] | None = None

    # -- helpers ---------------------------------------------------------------
    def one(self, sql: str, params: tuple) -> tuple | None:
        self.cur.execute(sql, params)
        return self.cur.fetchone()

    def all(self, sql: str, params: tuple) -> list[tuple]:
        self.cur.execute(sql, params)
        return [tuple(r) for r in self.cur.fetchall()]

    def check(self, name: str, ok: bool) -> bool:
        self.result.checks[name] = OK if ok else BAD
        return ok

    def mark(self, name: str, outcome: str) -> None:
        self.result.checks[name] = outcome

    def field_diff(self, name: str) -> None:
        fm = self.result.field_mismatches
        fm[name] = fm.get(name, 0) + 1

    def snaptrade_bindings(self) -> set[Any]:
        """SnapTrade bindings linked to the canonical account (cached)."""
        if self._bindings is None:
            rows = self.all(
                SQL_SOURCE_BINDINGS, (self.owner, self.account, MIRROR_SOURCE)
            )
            self._bindings = {r[0] for r in rows if r[0] is not None}
        return self._bindings

    def erased_bindings(self) -> set[Any]:
        """Tombstoned bindings that are linked to this account."""
        tombstoned = {r[0] for r in self.all(SQL_TOMBSTONES, (self.owner,))}
        return tombstoned & self.snaptrade_bindings() if tombstoned else set()

    def absent(self) -> VerifyResult:
        """No generation row: ``erased`` only on account and target evidence."""
        res = self.result
        target = _snap.RECEIPT_TARGET.get(self.resource, _act.RECEIPT_TARGET)
        tombstoned = bool(self.all(SQL_TOMBSTONES, (self.owner,)))
        target_erased = tombstoned and bool(
            self.all(SQL_ERASED_RECEIPTS, (self.owner, target, MIRROR_SOURCE))
        )
        erased = target_erased and bool(self.erased_bindings())
        res.status = STATUS_ERASED if erased else STATUS_NOT_FOUND
        res.erasure_possible = target_erased and not erased
        self.mark("generation", ERASED if erased else MISSING)
        return res

    # -- flow -------------------------------------------------------------------
    def run(self, key: tuple[str, Any]) -> VerifyResult:
        res = self.result
        kind, value = key
        sql = SQL_GENERATION_BY_ID if kind == "id" else SQL_GENERATION_BY_NO
        gen = self.one(sql, (self.owner, self.account, self.resource, value))
        if gen is None:
            return self.absent()
        gen_id, gen_no, snapshot_id, receipt_id, gen_as_of, _marker = gen
        res.generation_id, res.generation_no = gen_id, int(gen_no)
        res.receipt_id, res.snapshot_id = receipt_id, snapshot_id
        self.mark("generation", OK)
        receipt = self.one(SQL_RECEIPT, (self.owner, receipt_id))
        if receipt is None:
            self.mark("receipt", MISSING)
            res.status = STATUS_EVIDENCE_MISSING
            return res
        if receipt[6] == "erased":
            self.mark("receipt", ERASED)
            res.status = STATUS_ERASED
            return res
        self.check("receipt.status", receipt[6] == "committed")
        res.hashes["receipt"] = _prefix(receipt[1])
        res.source_kind = receipt[2]
        if self.resource == _act.RESOURCE:
            self.activities(gen_id, receipt)
        else:
            self.snapshot(snapshot_id, gen_as_of, receipt)
        res.status = self.status()
        return res

    def status(self) -> str:
        outcomes = set(self.result.checks.values())
        if BAD in outcomes:
            return STATUS_MISMATCH
        if MISSING in outcomes or ERASED in outcomes:
            return STATUS_EVIDENCE_MISSING
        if self.result.legacy:
            return STATUS_LEGACY_UNVERIFIED
        if NOT_CHECKED in outcomes:
            return STATUS_MATCH_WITHOUT_MIRROR
        return STATUS_MATCH

    # -- snapshots ----------------------------------------------------------------
    def snapshot(self, snapshot_id: Any, gen_as_of: Any, receipt: tuple) -> None:
        res = self.result
        receipt_id, receipt_sha, receipt_source, target, approval_ref, raw, _ = receipt
        self.check("receipt.target", target == _snap.RECEIPT_TARGET[self.resource])
        snap = (
            None
            if snapshot_id is None
            else self.one(SQL_SNAPSHOT, (self.owner, snapshot_id))
        )
        if snap is None:
            self.mark("snapshot", MISSING)
            return
        (
            _sid,
            account_id,
            resource,
            source_kind,
            as_of,
            observed,
            completeness,
            row_count,
            snap_sha,
            source_ref,
            adapter,
            normalizer,
        ) = snap
        self.mark("snapshot", OK)
        self.check(
            "snapshot.identity", (account_id, resource) == (self.account, self.resource)
        )
        self.check("receipt.source_kind", receipt_source == source_kind)
        self.check("generation.valid_as_of", gen_as_of == as_of)
        if self.resource == "positions":
            rows: tuple = tuple(
                _position(r) for r in self.all(SQL_POSITIONS, (self.owner, snapshot_id))
            )
        else:
            rows = tuple(
                _balance(r) for r in self.all(SQL_BALANCES, (self.owner, snapshot_id))
            )
        res.rows = len(rows)
        if int(row_count) > 0 and not rows:
            self.mark("rows", MISSING)  # nothing left to rebuild from
            return
        self.check("rows.count", len(rows) == int(row_count))
        counts = _counts(raw)
        self.check(
            "receipt.record_counts",
            counts.get("rows") == int(row_count)
            and counts.get(self.resource) == int(row_count),
        )
        candidate = _snap.SnapshotCandidate(
            owner_id=self.owner,
            account_id=account_id,
            resource=resource,
            source_kind=source_kind,
            valid_as_of=as_of,
            observed_at=observed,
            completeness=completeness,
            adapter_version=adapter,
            normalizer_version=normalizer,
            source_ref=source_ref,
            policy_epoch=0,
            positions=rows if resource == "positions" else (),
            balances=rows if resource == "balances" else (),
        )
        res.hashes["snapshot"] = _prefix(snap_sha)
        if _legacy.SOURCE_KIND in (source_kind, receipt_source):
            self.legacy(snapshot_id, receipt, completeness, adapter, source_ref)
            self.mirror(candidate, source_ref, receipt_sha)
            return
        rebuilt = candidate.candidate_sha256
        res.hashes["rebuilt"] = _prefix(rebuilt)
        self.check("snapshot.candidate_sha256", rebuilt == snap_sha)
        self.check("receipt.candidate_sha256", rebuilt == receipt_sha)
        self.lineage(snapshot_id, receipt_id, source_kind, source_ref, normalizer)
        self.decision(approval_ref, candidate)
        self.mirror(candidate, source_ref, receipt_sha)

    def legacy(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        snapshot_id: Any,
        receipt: tuple,
        completeness: Any,
        adapter: Any,
        source_ref: Any,
    ) -> None:
        """#1625: what can be checked on a ``csv_legacy`` generation.

        The snapshot hash is the importer's: keyed (an HMAC account digest) and
        over legacy-source keys, so it is ``not_rebuildable`` here. What is
        checked instead: the receipt hash is the legacy publisher's hash of the
        snapshot id, the receipt has no approval (legacy data is never
        accepted), the header carries ``legacy_unverified`` and the importer's
        adapter marker, and the lineage row names the legacy publisher. Row
        counts were checked by the caller. A tampered fact value in a child row
        is not detectable (nothing rebuildable hashes it): such a generation can
        only ever answer ``legacy_unverified``, never ``match``.
        """
        receipt_id, receipt_sha, _source, _target, approval_ref, _raw, _st = receipt
        self.result.legacy["reason"] = "importer_hash_not_rebuildable"
        self.mark("snapshot.candidate_sha256", NOT_REBUILDABLE)
        self.check(
            "receipt.candidate_sha256",
            receipt_sha == _legacy.receipt_sha256(snapshot_id),
        )
        self.check("legacy.completeness", completeness in _legacy.UNVERIFIED)
        self.check("legacy.adapter_version", _legacy.is_importer_marker(adapter))
        self.check("receipt.approval_ref", approval_ref is None)
        self.mark("decision", SKIPPED)
        self.lineage(
            snapshot_id,
            receipt_id,
            _legacy.SOURCE_KIND,
            source_ref,
            _legacy.PUBLISHER_VERSION,
        )

    def lineage(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        snapshot_id: Any,
        receipt_id: Any,
        source_kind: Any,
        source_ref: Any,
        normalizer: Any,
    ) -> None:
        rows = self.all(SQL_LINEAGE, (self.owner, "account_snapshots", snapshot_id))
        if not rows:
            self.mark("lineage", MISSING)
            return
        self.check(
            "lineage",
            (source_kind, source_ref, normalizer, receipt_id) in rows,
        )

    def decision(self, approval_ref: Any, candidate: _snap.SnapshotCandidate) -> None:
        if approval_ref is None:
            self.mark("decision", MISSING)
            return
        row = self.one(SQL_DECISION, (self.owner, approval_ref))
        if row is None:
            self.mark("decision", MISSING)
            return
        ref, outcome, decided_by, review_sha = row
        self.check("decision.outcome", outcome == "accepted")
        self.check("decision.candidate_ref", ref == candidate.candidate_ref)
        if decided_by == "auto_policy":
            self.mark("decision.owner_review_sha256", SKIPPED)
        else:
            self.check(
                "decision.owner_review_sha256",
                review_sha == candidate.candidate_sha256,
            )

    # -- mirror -------------------------------------------------------------------
    def mirror(
        self, candidate: _snap.SnapshotCandidate, source_ref: Any, receipt_sha: Any
    ) -> None:
        info = self.result.mirror
        match = _BATCH_REF.fullmatch(source_ref or "")
        # "Is SnapTrade" comes from the account's links too, not only from the
        # stored source_kind, which a consistent edit could flip.
        snaptrade = candidate.source_kind == MIRROR_SOURCE
        if not snaptrade and not self.snaptrade_bindings():
            self.mark("mirror", SKIPPED)  # no SnapTrade source for this account
            return
        if self.mirror_schema is None:
            self.mark("mirror", NOT_CHECKED)
            info["reason"] = "mirror_disabled"
            return
        if not snaptrade and match is None:
            self.mark("mirror", NOT_CHECKED)
            info["reason"] = "snaptrade_linked_account_without_batch"
            return
        if match is None:
            self.mark("mirror", MISSING)
            info["reason"] = "source_ref_not_a_batch"
            return
        batch_id = match.group(1).lower()
        info["batch_id"] = batch_id
        sql = mirror_sql(self.mirror_schema)
        batch = self.one(sql["batch"], (batch_id,))
        if batch is None:
            erased = bool(self.erased_bindings())
            self.mark("mirror", ERASED if erased else MISSING)
            return
        _bid, binding, remote_account, resource, state, b_rows, adapter, committed = (
            batch
        )
        self.mark("mirror", OK)
        self.check("mirror.resource", resource == MIRROR_RESOURCE[self.resource])
        self.check(
            "mirror.completion_state",
            committed is not None and state == candidate.completeness,
        )
        self.check("mirror.adapter_version", adapter == candidate.adapter_version)
        linked = self.all(
            SQL_ACCOUNT_LINK,
            (self.owner, self.account, MIRROR_SOURCE, binding, remote_account),
        )
        self.check("mirror.account_link", bool(linked))
        if self.resource == "positions":
            typed = self.all(sql["positions"], (batch_id,))
        else:
            typed = self.all(sql["balances"], (batch_id,))
        info["rows"] = len(typed)
        self.check("mirror.row_count", len(typed) == int(b_rows) == len(candidate.rows))
        if self.resource == "positions":
            rows = self.project_positions(candidate, typed)
        else:
            rows = self.project_balances(candidate, typed)
        if rows is None:
            return
        kw: dict[str, Any] = (
            {"positions": rows} if self.resource == "positions" else {"balances": rows}
        )
        rebuilt = replace(candidate, **kw).candidate_sha256
        self.result.hashes["mirror_rebuilt"] = _prefix(rebuilt)
        self.check("mirror_rebuild.candidate_sha256", rebuilt == receipt_sha)

    def project_positions(
        self, candidate: _snap.SnapshotCandidate, typed: list[tuple]
    ) -> tuple | None:
        info = self.result.mirror
        aliases = dict(self.all(SQL_ALIASES, (self.owner, MIRROR_SOURCE)))
        stored = {r.key(): r for r in candidate.positions}
        out = []
        unmapped = unmatched = 0
        carried = {
            "market_value",
            "counted_in_cash",
            "acquired_date",
            "term",
            "share_source",
            "row_kind",
        }
        for t in typed:
            (
                rid,
                disc,
                units,
                units_st,
                price,
                price_st,
                basis,
                basis_st,
                semantics,
                currency,
                cash_eq,
            ) = t
            instrument = aliases.get(f"{MIRROR_SOURCE}:{rid}")
            if instrument is None:
                unmapped += 1
                continue
            base = stored.pop((instrument, disc), None)
            if base is None:
                unmatched += 1
                continue
            new = {
                "units": _amount(units, units_st),
                "price": _amount(price, price_st),
                "currency": currency,
                "cash_equivalent": _flag(cash_eq),
            }
            if semantics == "total":
                new["cost_basis_total"] = _amount(basis, basis_st)
                carried.add("cost_basis_per_unit")
            elif semantics == "per_unit":
                new["cost_basis_per_unit"] = _amount(basis, basis_st)
                carried.add("cost_basis_total")
            else:
                carried |= {"cost_basis_total", "cost_basis_per_unit"}
            for name, value in new.items():
                if _differs(getattr(base, name), value):
                    self.field_diff(name)
            out.append(replace(base, **new))
        info["unmapped"] = unmapped
        info["unmatched"] = unmatched + len(stored)
        info["carried_fields"] = sorted(carried)
        if unmapped:  # the alias evidence is not retained: cannot rebuild
            self.mark("mirror.instrument_mapping", MISSING)
            return None
        if not self.check("mirror.row_keys", not unmatched and not stored):
            return None
        return tuple(out)

    def project_balances(
        self, candidate: _snap.SnapshotCandidate, typed: list[tuple]
    ) -> tuple | None:
        info = self.result.mirror
        stored = {r.key(): r for r in candidate.balances}
        out = []
        unmatched = 0
        for component, currency, amount, amount_st in typed:
            base = stored.pop((component, currency), None)
            if base is None:
                unmatched += 1
                continue
            value = _amount(amount, amount_st)
            if _differs(base.amount, value):
                self.field_diff("amount")
            out.append(replace(base, amount=value))
        info["unmapped"] = 0
        info["unmatched"] = unmatched + len(stored)
        info["carried_fields"] = ["sign_convention"]
        if not self.check("mirror.row_keys", not unmatched and not stored):
            return None
        return tuple(out)

    # -- activities ---------------------------------------------------------------
    def activities(self, gen_id: Any, receipt: tuple) -> None:
        res = self.result
        _rid, _sha, source, target, _approval, raw, _status = receipt
        self.check("receipt.target", target == _act.RECEIPT_TARGET)
        self.mark("receipt.candidate_sha256", NOT_REBUILDABLE)
        if source == MIRROR_SOURCE or self.snaptrade_bindings():
            # transactions are not projected from the mirror
            self.mark("mirror", NOT_CHECKED)
            res.mirror["reason"] = "activities_not_projected"
        else:
            self.mark("mirror", SKIPPED)
        revisions = self.all(SQL_REVISIONS, (self.owner, gen_id))
        res.rows = len(revisions)
        counts = _counts(raw)
        written = sum(
            counts.get(a, 0)
            for a in (_act.ROW_CREATED, _act.ROW_CORRECTED, _act.ROW_CANCELLED)
        )
        # #1607: a supersession writes the new activity's revision 1 and the
        # old activity's retiring revision
        superseded = counts.get(_act.ROW_SUPERSEDED, 0)
        written += 2 * superseded
        if written and not revisions:
            self.mark("rows", MISSING)
            return
        self.check("rows.count", len(revisions) == written)
        names = ("id", "valid_as_of", "original_type")
        bad = lineage_bad = 0
        for rev in revisions:
            rec = dict(zip(names, rev[:3]))
            n = len(_act.REVISION_AMOUNTS)
            amounts = rev[3 : 3 + 2 * n]
            rest = rev[3 + 2 * n :]
            currency, description, stored_sha = rest[0], rest[1], rest[2]
            header = rest[3:9]
            account_id = rest[9]
            if account_id != self.account:
                bad += 1
                continue
            row = _act.ActivityRevisionRow(
                lineage_key="",
                activity_class=header[0],
                trade_date=cast(date, _day(header[1])),
                original_type=rec["original_type"],
                currency=currency,
                valid_as_of=rec["valid_as_of"],
                trade_at=header[2],
                time_precision=header[3],
                settle_date=_day(header[4]),
                instrument_id=header[5],
                description=description,
                **cast(
                    dict[str, Any],
                    {
                        name: _amount(amounts[2 * i], amounts[2 * i + 1])
                        for i, name in enumerate(_act.REVISION_AMOUNTS)
                    },
                ),
            )
            # #1704: a stored zero may have been hashed as -0 (signed_zero_variants)
            if stored_sha not in {
                replace(
                    row, lifecycle=lc, **dict(zip(_act.REVISION_AMOUNTS, amts))
                ).content_sha256
                for amts in _act.signed_zero_variants(
                    [getattr(row, n) for n in _act.REVISION_AMOUNTS]
                )
                for lc in _act.LIFECYCLES
            }:
                bad += 1
            linked = self.all(
                SQL_LINEAGE, (self.owner, "activity_revisions", rec["id"])
            )
            if not any(r[3] == receipt[0] for r in linked):
                lineage_bad += 1
        if bad:
            res.field_mismatches["revision_content"] = bad
        self.check("revisions.content_sha256", bad == 0)
        # #1607: follow the cross-activity link: one row per superseded row,
        # its retiring revision and the new activity both written here
        links = self.all(SQL_SUPERSESSIONS, (self.owner, gen_id))
        ids = {r[0] for r in revisions}
        self.check(
            "supersessions",
            len(links) == superseded and all(lk[0] in ids for lk in links),
        )
        self.check("lineage", lineage_bad == 0)


def _differs(a: Amount | Any, b: Amount | Any) -> bool:
    if isinstance(a, Amount) and isinstance(b, Amount):
        if a.state is not b.state:
            return True
        return (a.value is None) != (b.value is None) or (
            a.value is not None and a.value != b.value
        )
    return a != b


# ---- entry points ---------------------------------------------------------------------


def _check_session(cur: Any, database: str) -> None:
    cur.execute(SQL_DATABASE)
    row = cur.fetchone()
    name = row[0] if row else None
    if name != database or name in REFUSED_DATABASES:
        raise VerifyRefused("refused_database")


def _rollback(conn: Any) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        logger.debug("verifier rollback failed (connection lost)")


def verify_generation(  # pylint: disable=too-many-arguments
    conn: Any,
    owner_id: str,
    account_id: str,
    resource: str,
    generation: str | int,
    *,
    database: str = PORTFOLIO_DATABASE,
    mirror_database: str | None = MIRROR_DATABASE,
) -> VerifyResult:
    """Rebuild one canonical generation from retained evidence and compare it.

    ``conn`` is a DB-API connection for a verifier user (see :func:`grants_sql`).
    ``generation`` is a generation id (UUID) or number. ``mirror_database`` is
    the source-mirror schema on the same server; ``None`` skips the mirror
    rebuild. Never writes: one read-only transaction, rolled back. Raises
    :class:`VerifyRefused` for invalid input or a non-canonical session.
    """
    _check_id(owner_id)
    _check_id(account_id)
    if resource not in RESOURCES:
        raise VerifyRefused("unsupported_resource")
    key = _generation_key(generation)
    if mirror_database is not None:
        mirror_sql(mirror_database)  # validate before any SQL
    try:
        # inside the handler: a driver error here (connect-time access denied,
        # lost connection) must also become class name and errno only
        cur = conn.cursor()
        _check_session(cur, database)
        cur.execute(SQL_BEGIN)
        result = _Run(
            cur, owner_id, account_id, resource, mirror_schema=mirror_database
        ).run(key)
    except VerifyError:
        raise
    except Exception as exc:
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        raise VerifyError(
            f"database error: {type(exc).__name__} errno={code}"
        ) from None
    finally:
        _rollback(conn)
    logger.info(
        "generation verify %s: status=%s rows=%s mismatches=%d",
        resource,
        result.status,
        result.rows,
        len(result.mismatches),
    )
    return result


def grants_sql(
    database: str = PORTFOLIO_DATABASE, role: str = "pdp_generation_verifier"
) -> str:
    """Column ``SELECT`` grants the verifier needs beyond ``pdp_reader``.

    Text only (privileges.md); the owner applies it after the publication,
    owner-decision (``owner_review_sha256``) and erasure migrations. The
    verifier user also holds all of ``pdp_reader`` (canonical facts with their
    amount columns, generations, links, aliases) and ``pdp_mirror_reader``
    (typed mirror rows with amounts, and batches). This role adds no amount
    column, and nothing but ``SELECT``.
    """
    d = database
    return "\n".join(
        [
            f"CREATE ROLE IF NOT EXISTS '{role}';",
            "GRANT SELECT (id, owner_id, candidate_sha256, source_kind, target, "
            f"approval_ref, record_counts, status) ON {d}.ingest_receipts "
            f"TO '{role}';",
            "GRANT SELECT (id, owner_id, candidate_ref, outcome, decided_by, "
            f"owner_review_sha256) ON {d}.reconciliation_decisions TO '{role}';",
            "GRANT SELECT (owner_id, canonical_table, canonical_ref, source_kind, "
            f"source_ref, normalizer_version, receipt_id) ON {d}.source_lineage "
            f"TO '{role}';",
            f"GRANT SELECT (id, owner_id, binding_id) ON {d}.erasure_tombstones "
            f"TO '{role}';",
        ]
    )


def connect_verifier(
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> Any:
    """Open a verifier connection from ``PDP_VERIFIER_DB_*`` only."""
    if database in REFUSED_DATABASES:
        raise VerifyRefused("refused_database")
    conn = connect(database, env_prefix=ENV_PREFIX)
    autocommit = getattr(conn, "autocommit", None)
    if callable(autocommit):
        autocommit(False)
    return conn


# ---- CLI --------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m portfolio_utils.portfolio_db.rebuild_verifier",
        description=(
            "Read-only: rebuild one accepted canonical generation from retained "
            "evidence and compare it with its receipt and hashes (SC-017, #1649). "
            f"Needs PDP_VERIFIER_DB_* settings and {OWNER_ID_ENV}. Exit 0 match, 7 match without "
            "the required mirror rebuild, 3 mismatch, 4 evidence missing, "
            "5 erased, 6 not found, 2 refused, 1 failure."
        ),
    )
    p.add_argument("--emit-grants", action="store_true", help="print grant text")
    p.add_argument("--owner")
    p.add_argument("--account")
    p.add_argument("--resource", choices=RESOURCES)
    p.add_argument("--generation", help="generation id (UUID) or number")
    p.add_argument(
        "--mirror-schema",
        default=MIRROR_DATABASE,
        help="source-mirror schema on the same server",
    )
    p.add_argument("--no-mirror", action="store_true", help="skip the mirror rebuild")
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    connect: Callable[[], Any] | None = None,
    out: Callable[[str], None] = print,
    environ: Mapping[str, str] | None = None,
) -> int:
    """CLI entry point. Prints one JSON object (ids, counts, codes).

    ``environ`` (default ``os.environ``) supplies ``IMPORT_WIZARD_OWNER_ID``.
    """
    args = _parser().parse_args(argv)
    if args.emit_grants:
        out(grants_sql())
        return 0
    missing = [
        n
        for n in ("owner", "account", "resource", "generation")
        if getattr(args, n) is None
    ]
    if missing:
        out(json.dumps({"refused": "missing_arguments", "arguments": missing}))
        return 2
    try:
        check_owner(args.owner, os.environ if environ is None else environ)
    except Refused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    try:
        conn = (connect or connect_verifier)()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        out(json.dumps({"error": "connect_failed", "class": type(exc).__name__}))
        return 1
    try:
        result = verify_generation(
            conn,
            args.owner,
            args.account,
            args.resource,
            args.generation,
            mirror_database=None if args.no_mirror else args.mirror_schema,
        )
        out(json.dumps(result.as_dict(), sort_keys=True, default=str))
        return EXIT_CODES[result.status]
    except VerifyRefused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    except VerifyError as exc:
        out(json.dumps({"error": str(exc)}))
        return 1
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            logger.debug("verifier CLI close failed")


if __name__ == "__main__":
    sys.exit(main())
