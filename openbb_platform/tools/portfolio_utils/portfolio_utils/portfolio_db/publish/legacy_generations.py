"""Publish legacy CSV positions as effective ``csv_legacy`` generations (#1625).

The legacy importer (FS-012b, :mod:`..legacy_import`) writes ``csv_legacy``
positions snapshots marked ``legacy_unverified`` but no
``canonical_generations`` row: its role is INSERT-only, so it could never
retire a previous generation on re-import, and every canonical reader (PM,
advisor, reporting) reads only ``effective_marker = 1`` generations. Without
this step a legacy-only account reads as ``miss``.

This step (owner decision G2 option a) runs as its own narrow role,
``pdp_legacy_publisher`` (:func:`grants_sql`), and for each account of one
owner that has ``csv_legacy`` positions snapshots, in ONE InnoDB transaction
per account:

* locks the chain head (``FOR UPDATE``, the same lock every publisher takes),
  so it serializes with the snapshot publisher, owner rollback and erasure;
* **never touches a chain another source has written**: if any generation of
  the account's positions chain came from a non-legacy receipt (SnapTrade,
  CSV import, manual), nothing is published (``non_legacy_chain``). Legacy
  data fills only chains nothing better has filled, and a later SnapTrade or
  CSV publish supersedes it through the normal publisher;
* picks the newest legacy snapshot by ``(valid_as_of, observed_at)``; a tie
  between two different snapshots is refused (``ambiguous_newest``), never
  resolved by an arbitrary id. A snapshot not labelled ``legacy_unverified``
  or not carrying the importer's ``adapter_version`` marker
  (``legacy_import/<n>``) is refused (``not_unverified``): legacy data is never
  published as verified, and a ``partial`` or marker-less ``csv_legacy`` row
  was not written by the importer (review of #1625). Residual risk: a trigger
  cannot tell which account inserts (``CURRENT_USER()`` in a trigger is its
  definer; see ``migrate_generation_intervals``), so a role holding INSERT on
  ``account_snapshots`` (``pdp_legacy_importer``, ``pdp_publisher``) could still
  plant a ``legacy_unverified`` row with the marker and have it published
  here. It is published only as ``legacy_unverified`` (blocking: drift and
  rebalance stay blocked), only on a chain no other source wrote, and
  ``pdp_publisher`` can already publish generations itself;
* publishes it only when it is newer than the generation in force (the
  pointer never moves back): a receipt (``snapshot:positions``, approval
  NULL, policy epoch 0, as the importer's receipts), the previous legacy
  generation's marker cleared and the new one set, the chain's in-force
  interval moved (#1643), lineage and the ``private_no_model`` class, all in
  the same transaction. A re-import therefore supersedes the previous legacy
  generation atomically: readers see the old or the new one, never both and
  never neither;
* is exactly once: the receipt hash is derived from the snapshot id and the
  receipt key is unique, so a rerun returns ``already_current`` /
  ``already_published`` without writing.

The published generation keeps the snapshot's ``legacy_unverified`` label,
so readers report it ``partial`` (blocking): cash coverage
``legacy_positions`` (#1613), and drift and rebalance stay blocked.

Currency (operator note): the legacy table carries no currency, so every
legacy position row is ``XXX`` (ISO 4217 "no currency", never assumed USD). A
household that mixes a legacy account with a USD account (SnapTrade, CSV,
manual) therefore reads as ``mixed_currency``: nothing is summed and the read
is blocking. That is intended (fail closed), not a publish failure; it clears
once a non-legacy source publishes that account's positions.

Only older legacy snapshots stay unpublished evidence; history before the
first publish is not backfilled into generations.

DRY RUN is the default: the same locking reads run and the transaction is
rolled back before any write; only counts per outcome are printed (no ids,
labels, symbols or amounts). ``--apply`` needs ``--yes`` or a typed
confirmation of the target database name.

Owner commands (``PDP_LEGACY_PUBLISHER_DB_*`` for a user holding only
``pdp_legacy_publisher``; apply the grants after ``migrate_publication`` and
``migrate_generation_intervals`` phase 2)::

    python -m portfolio_utils.portfolio_db.publish.legacy_generations --emit-grants
    python -m portfolio_utils.portfolio_db.publish.legacy_generations \
        --owner-label <label>                 # dry run, counts only
    python -m portfolio_utils.portfolio_db.publish.legacy_generations \
        --owner-label <label> --apply
"""

# CLI: prints are its output (counts and fixed names only, never values).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .. import intervals as _intervals
from .._migrate import (
    PORTFOLIO_DATABASE,
    MissingSettings,
    TargetMismatch,
    TargetRefused,
    _db_error_types,
    _describe,
    default_connect,
    resolve_target,
)
from . import snapshots as _snap

logger = logging.getLogger(__name__)

ROLE = "pdp_legacy_publisher"
ENV_PREFIX = "PDP_LEGACY_PUBLISHER_DB_"
PUBLISHER_VERSION = "legacy_generations/1"  # fits lineage normalizer_version
SOURCE_KIND = "csv_legacy"
RESOURCE = "positions"
RECEIPT_TARGET = _snap.RECEIPT_TARGET[RESOURCE]
UNVERIFIED = ("legacy_unverified",)  # never "partial": the importer never writes it
# adapter_version the importer stamps on every snapshot (legacy_import/<n>)
IMPORTER_MARKER = "legacy_import/"

PUBLISHED = "published"
ALREADY_CURRENT = "already_current"
ALREADY_PUBLISHED = "already_published"
OLDER = "older_than_effective"
NON_LEGACY_CHAIN = "non_legacy_chain"
AMBIGUOUS = "ambiguous_newest"
NOT_UNVERIFIED = "not_unverified"
OUTCOMES = (
    PUBLISHED,
    ALREADY_CURRENT,
    ALREADY_PUBLISHED,
    OLDER,
    NON_LEGACY_CHAIN,
    AMBIGUOUS,
    NOT_UNVERIFIED,
)
FAULT_STAGES = ("receipt", "superseded", "generation", "lineage", "before_commit")

# ---- SQL (fixed text; every value is a %s parameter) ----------------------------

SQL_OWNER = "SELECT id FROM owners WHERE label = %s"
SQL_LEGACY_ACCOUNTS = (
    "SELECT DISTINCT account_id FROM account_snapshots WHERE owner_id = %s "
    "AND resource = 'positions' AND source_kind = 'csv_legacy' ORDER BY account_id"
)
# Any generation of the chain whose receipt is not a legacy one: the chain
# belongs to a better source and the legacy step never touches it.
SQL_NON_LEGACY_IN_CHAIN = (
    "SELECT COUNT(*) FROM canonical_generations g JOIN ingest_receipts r "
    "ON r.owner_id = g.owner_id AND r.id = g.receipt_id "
    "WHERE g.owner_id = %s AND g.account_id = %s AND g.resource = 'positions' "
    "AND r.source_kind <> 'csv_legacy'"
)
# The two newest legacy snapshots (two, to detect a tie).
SQL_NEWEST_LEGACY = (
    "SELECT id, valid_as_of, observed_at, completeness, row_count, source_ref, "
    "adapter_version FROM account_snapshots WHERE owner_id = %s AND account_id = %s "
    "AND resource = 'positions' AND source_kind = 'csv_legacy' "
    "ORDER BY valid_as_of DESC, observed_at DESC LIMIT 2"
)
SQL_RECEIPT = (
    "SELECT id FROM ingest_receipts WHERE owner_id = %s AND target = %s "
    "AND candidate_sha256 = %s"
)


PublishRefused = _snap.PublishRefused  # the session check refuses (code only)


class LegacyPublishError(RuntimeError):
    """A legacy generation could not be published (codes only, never values)."""


@dataclass
class LegacyPublishReport:
    """Counts per outcome (accounts), never ids, labels or amounts."""

    apply: bool
    outcomes: Counter = field(default_factory=Counter)

    def lines(self) -> list[str]:
        """Printable counts."""
        mode = "apply" if self.apply else "dry run (nothing written)"
        out = [f"legacy generations: {mode}"]
        for name in OUTCOMES:
            if self.outcomes.get(name):
                out.append(f"  {name}: {self.outcomes[name]}")
        if not self.outcomes:
            out.append("  no csv_legacy positions snapshots for this owner")
        return out


def receipt_sha256(snapshot_id: str) -> str:
    """Receipt hash of the generation built from one legacy snapshot."""
    return hashlib.sha256(f"{PUBLISHER_VERSION}:{snapshot_id}".encode()).hexdigest()


def is_importer_marker(adapter_version: Any) -> bool:
    """Return True for the importer's ``legacy_import/<n>`` adapter version only."""
    if not isinstance(adapter_version, str):
        return False
    rest = adapter_version[len(IMPORTER_MARKER) :]
    return adapter_version.startswith(IMPORTER_MARKER) and rest.isdigit()


def decide(
    non_legacy: int,
    newest: list[tuple],
    effective: tuple[Any, Any, Any] | None,
    receipt_found: bool,
) -> str | None:
    """Outcome for one chain; None means publish ``newest[0]``.

    ``newest`` holds up to two ``(id, valid_as_of, observed_at, completeness,
    row_count, source_ref, adapter_version)`` rows, newest first; ``effective`` is ``(snapshot_id, valid_as_of,
    observed_at)`` of the generation in force, or None.
    """
    if non_legacy:
        return NON_LEGACY_CHAIN
    top = newest[0]
    if len(newest) > 1 and tuple(newest[1][1:3]) == tuple(top[1:3]):
        return AMBIGUOUS
    if top[3] not in UNVERIFIED or not is_importer_marker(top[6]):
        return NOT_UNVERIFIED
    if effective is not None and effective[0] == top[0]:
        return ALREADY_CURRENT
    if receipt_found:
        return ALREADY_PUBLISHED
    if effective is not None and (top[1], top[2]) <= (effective[1], effective[2]):
        return OLDER
    return None


def _noop(_stage: str) -> None:
    return None


def _effective(cur: Any, owner: str, account: str, head: Any) -> tuple | None:
    """``(snapshot_id, valid_as_of, observed_at)`` and the row of the generation."""
    current = head if head is not None and head[2] == 1 else None
    if head is not None and current is None:
        # #1640: an owner rollback (or erasure restore) left an older one in force
        cur.execute(_snap.SQL_LOCK_EFFECTIVE, (owner, account, RESOURCE))
        current = cur.fetchone()
    if current is None:
        return None
    cur.execute(_snap.SQL_SNAPSHOT_OBSERVED, (owner, current[4]))
    obs = cur.fetchone()
    return current, (current[4], current[3], obs[0] if obs else current[3])


def _publish_chain(  # pylint: disable=too-many-arguments,too-many-locals
    conn: Any,
    cur: Any,
    owner: str,
    account: str,
    *,
    apply: bool,
    now: Callable[[], datetime],
    fault: Callable[[str], None],
) -> str:
    cur.execute(_snap.SQL_LOCK_CHAIN, (owner, account, RESOURCE))
    head = cur.fetchone()
    cur.execute(SQL_NON_LEGACY_IN_CHAIN, (owner, account))
    row = cur.fetchone()
    non_legacy = int(row[0]) if row else 0
    cur.execute(SQL_NEWEST_LEGACY, (owner, account))
    newest = [tuple(r) for r in cur.fetchall()]
    if not newest:  # pragma: no cover - the account list came from these rows
        return ALREADY_CURRENT
    found = _effective(cur, owner, account, head) if not non_legacy else None
    current, effective = found if found is not None else (None, None)
    snapshot_id = newest[0][0]
    sha = receipt_sha256(snapshot_id)
    cur.execute(SQL_RECEIPT, (owner, RECEIPT_TARGET, sha))
    outcome = decide(non_legacy, newest, effective, cur.fetchone() is not None)
    if outcome is not None:
        return outcome
    if not apply:
        return PUBLISHED
    _id, as_of, _observed, _completeness, row_count, source_ref, _adapter = newest[0]
    stamp = _snap._db_ts(now())  # pylint: disable=protected-access
    receipt_id = str(uuid.uuid4())
    counts = json.dumps({"rows": int(row_count), RESOURCE: int(row_count)})
    cur.execute(
        _snap.SQL_INSERT_RECEIPT,
        (
            receipt_id,
            owner,
            sha,
            SOURCE_KIND,
            RECEIPT_TARGET,
            None,  # no reconciliation decision: legacy data stays unverified
            0,  # policy epoch of the importer's receipts
            counts,
            "committed",
            stamp,
        ),
    )
    fault("receipt")
    if current is not None:
        cur.execute(_snap.SQL_SUPERSEDE, (stamp, owner, current[0]))
        if cur.rowcount != 1:
            raise LegacyPublishError("effective_pointer_moved")
        fault("superseded")
    generation_id = str(uuid.uuid4())
    generation_no = int(head[1]) + 1 if head is not None else 1
    cur.execute(
        _snap.SQL_INSERT_GENERATION,
        (
            generation_id,
            owner,
            account,
            RESOURCE,
            generation_no,
            snapshot_id,
            receipt_id,
            as_of,
            stamp,
            1,
        ),
    )
    _intervals.move(
        cur,
        (owner, account, RESOURCE),
        stamp,
        "publish",
        (generation_id, generation_no),
        LegacyPublishError,
    )
    fault("generation")
    cur.execute(
        _snap.SQL_INSERT_LINEAGE,
        (
            owner,
            "account_snapshots",
            snapshot_id,
            SOURCE_KIND,
            source_ref,
            PUBLISHER_VERSION,
            receipt_id,
        ),
    )
    cur.execute(
        _snap.SQL_INSERT_PRIVACY,
        (
            owner,
            "account_snapshots",
            snapshot_id,
            "private_no_model",
            json.dumps({"source_kind": SOURCE_KIND}),
            stamp,
        ),
    )
    fault("lineage")
    fault("before_commit")
    conn.commit()
    return PUBLISHED


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def publish_legacy_positions(
    conn: Any,
    owner_id: str,
    *,
    apply: bool = False,
    database: str = PORTFOLIO_DATABASE,
    now: Callable[[], datetime] = _utcnow,
    fault: Callable[[str], None] | None = None,
) -> LegacyPublishReport:
    """Publish the newest legacy positions snapshot of every legacy account.

    ``conn`` is a ``pdp_legacy_publisher`` connection (autocommit off). One
    transaction per account; a dry run (``apply=False``) rolls each back before
    any write. ``fault`` is a test hook called at each of :data:`FAULT_STAGES`.
    Raises :class:`LegacyPublishError` (that account rolled back; earlier
    accounts stay committed, a rerun continues exactly once).
    """
    hook = fault or _noop
    cur = conn.cursor()
    _snap._check_session(cur, database)  # pylint: disable=protected-access
    cur.execute(SQL_LEGACY_ACCOUNTS, (owner_id,))
    accounts = [r[0] for r in cur.fetchall()]
    conn.rollback()
    report = LegacyPublishReport(apply=apply)
    for account in accounts:
        cur.execute(_snap.SQL_ISOLATION)
        conn.begin()
        try:
            outcome = _publish_chain(
                conn, cur, owner_id, account, apply=apply, now=now, fault=hook
            )
        except BaseException:
            _snap._rollback(conn)  # pylint: disable=protected-access
            raise
        if outcome != PUBLISHED or not apply:
            conn.rollback()
        report.outcomes[outcome] += 1
    logger.info(
        "legacy generations (%s): %s",
        "apply" if apply else "dry run",
        dict(sorted(report.outcomes.items())),
    )
    return report


def grants_sql(database: str = PORTFOLIO_DATABASE) -> str:
    """GRANT text for ``pdp_legacy_publisher`` (text only; the owner applies it).

    Exactly what :func:`publish_legacy_positions` needs: column SELECT on the
    snapshot header (no amounts, no position rows) and on owners; SELECT and
    INSERT on generations and receipts with the two-column UPDATE that retires
    a generation; INSERT only on lineage and privacy; the #1643 interval
    grants. No DELETE, no decisions, no facts, no legacy schema, no ``*.*``.
    """
    db = database
    role = f"'{ROLE}'"
    return "\n".join(
        [
            "-- legacy generations publisher (#1625). Run after migrate_publication"
            " and migrate_generation_intervals phase 2.",
            f"CREATE ROLE IF NOT EXISTS {role};",
            f"GRANT SELECT (id, label) ON {db}.owners TO {role};",
            "GRANT SELECT (id, owner_id, account_id, resource, source_kind, "
            "valid_as_of, observed_at, completeness, row_count, source_ref, "
            "adapter_version) "
            f"ON {db}.account_snapshots TO {role};",
            f"GRANT SELECT, INSERT ON {db}.canonical_generations TO {role};",
            "GRANT UPDATE (effective_marker, superseded_at) ON "
            f"{db}.canonical_generations TO {role};",
            "GRANT SELECT (id, owner_id, source_kind, target, candidate_sha256), "
            f"INSERT ON {db}.ingest_receipts TO {role};",
            f"GRANT INSERT ON {db}.source_lineage TO {role};",
            f"GRANT INSERT ON {db}.privacy_classifications TO {role};",
            f"GRANT SELECT, INSERT ON {db}.{_intervals.TABLE} TO {role};",
            f"GRANT UPDATE (in_force_to) ON {db}.{_intervals.TABLE} TO {role};",
        ]
    )


class MissingOwner(RuntimeError):
    """The named owner does not exist."""


def find_owner(conn: Any, label: str) -> str:
    """Owner id for ``label`` (never created here)."""
    cur = conn.cursor()
    cur.execute(SQL_OWNER, (label,))
    row = cur.fetchone()
    conn.rollback()
    if row is None:
        raise MissingOwner("owner label not found in openbb_portfolio.owners")
    return row[0]


def connect_legacy_publisher(
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> Any:
    """Open a ``pdp_legacy_publisher`` connection from its own settings only."""
    target = resolve_target(database)
    conn = connect(target, env_prefix=ENV_PREFIX)
    autocommit = getattr(conn, "autocommit", None)
    if callable(autocommit):
        autocommit(False)
    return conn


def run_for_owner(
    owner_label: str,
    *,
    apply: bool,
    database: str = PORTFOLIO_DATABASE,
    connect: Callable[..., Any] = default_connect,
) -> LegacyPublishReport:
    """Connect, resolve the owner and publish (the CLI and the importer use it)."""
    conn = connect_legacy_publisher(database, connect)
    try:
        cur = conn.cursor()
        cur.execute(_snap.SQL_DATABASE)
        row = cur.fetchone()
        if not row or row[0] != database:
            raise TargetMismatch("connected database does not match the target")
        owner_id = find_owner(conn, owner_label)
        return publish_legacy_positions(conn, owner_id, apply=apply, database=database)
    finally:
        conn.close()


def main(
    argv: list[str] | None = None,
    *,
    connect: Callable[..., Any] = default_connect,
    out: Callable[[str], Any] = print,
    confirm: Callable[[str], str] = input,
) -> int:
    """CLI. Exit codes: 0 ok, 2 refused/aborted, 1 failure."""
    parser = argparse.ArgumentParser(
        description="publish legacy positions generations (dry run by default)"
    )
    parser.add_argument("--owner-label")
    parser.add_argument("--database", default=PORTFOLIO_DATABASE)
    parser.add_argument("--emit-grants", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    try:
        target = resolve_target(args.database)
    except TargetRefused as exc:
        out(str(exc))
        return 2
    if args.emit_grants:
        out(grants_sql(target))
        return 0
    if not args.owner_label:
        out("refused: --owner-label is required")
        return 2
    if args.apply and not args.yes:
        typed = confirm(f"type the database name to apply to {target}: ").strip()
        if typed != target:
            out("aborted: database name did not match")
            return 2
    try:
        report = run_for_owner(
            args.owner_label, apply=args.apply, database=target, connect=connect
        )
    except (MissingSettings, TargetMismatch, MissingOwner) as exc:
        out(f"aborted: {exc}")
        return 2
    except PublishRefused as exc:
        out(f"refused: {exc.code}")
        return 2
    except LegacyPublishError as exc:
        out(f"failed: {exc}")
        return 1
    except _db_error_types() as exc:
        out(_describe(exc))
        return 1
    for line in report.lines():
        out(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
