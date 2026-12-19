"""MySQL :class:`~.erasure.ErasureStore` (FS-039 #1580).

Runs as a user holding only ``pdp_eraser`` (``migrate_erasure`` and
``migrate_mirror_erasure`` grants; settings ``PDP_ERASER_DB_*``). One
connection, one InnoDB transaction across ``openbb_portfolio`` and the source
mirror (same instance; mirror tables are schema-qualified with a validated
name), so the deletions, the payload crypto-shred, the receipt status and the
tombstone row commit together or not at all.

Scope, never widened:

* **Mirror evidence** of one binding: every row whose ``binding_id`` (directly,
  through its batch or through its sync run) is the erased binding. Payloads are
  crypto-shredded (``ciphertext`` emptied, ``erased_at`` set) when no other
  binding observed them. ``source_instruments`` (provider reference) is kept.
* **Canonical derived outputs** of the owner with ``source_kind = 'snaptrade'``:
  snapshots and their rows, generations built from SnapTrade receipts or
  snapshots, lineage, AI-privacy rows of erased subjects, SnapTrade activity
  links, the revisions only they carried, activities with no other source, and
  transfer links between erased activities. Receipts stay, marked ``erased``.
  When an erased generation was effective, the generation in force before it
  becomes effective again (#1658: the nearest surviving predecessor along the
  chain's in-force intervals, so an owner rollback stays in force); with no
  such interval, the newest remaining (CSV, manual) generation of that account
  and resource. CSV and Bank of America views keep working (FR-046).
* **In-force history** (#1643, ``canonical_generation_intervals``): intervals
  of erased generations keep their bounds with ``generation_id`` cleared, so an
  as-of read inside one answers "erased" (no data), never another generation;
  a restore closes the chain's open interval at the erasure instant and opens
  the restored generation's there. Each affected chain's head generation is
  locked ``FOR UPDATE`` (chains in sorted order) before any activity mark or
  interval row, the
  same order as the publishers and the rollback, so they never deadlock.
* **Erasure era** (#1751, ``migrate_erasure_era``): the tombstone records
  ``erasure_era = 'intervals'`` only when every generation the erasure
  deletes had an in-force interval (checked before the ids are cleared), so
  the read API's pre-#1643 flag ``p`` can ignore it even when no
  ``erasure_restore`` interval was written (no generation left); otherwise
  ``'unproven'`` and ``p`` keeps the interval-timing rule (fail-closed).
* **Revision lifecycles** (#1683, ``activity_revision_lifecycles``): the
  lifecycle row of each revision it deletes goes with that revision. Since
  #1704 the eraser no longer deletes them itself: the lifecycle FK cascades
  from the revision delete (``migrate_erasure_lifecycle_guard``), so a
  lifecycle row never goes while its revision stays. The count is of the rows
  locked (``FOR SHARE``, after the chain heads) just before the revision
  deletes, i.e. the rows the cascade removes, not the plan's.
* **Supersession links** (#1607, ``activity_supersessions``): ids only; their
  activity, revision and generation FKs are ``ON DELETE CASCADE``, so they go
  with either side and the eraser never deletes them itself. As for the
  lifecycles, the tombstone counts the rows locked (``FOR SHARE``, after the
  chain heads) just before the revision deletes: a count, never the ids.
* An activity shared with another source whose *effective* revision came from
  SnapTrade is refused (``shared_activity_effective``): nothing is erased, the
  owner resolves the activity first.
* A kept revision whose ``supersedes_revision_id`` names an erased revision
  (#1673) is re-pointed to its nearest surviving predecessor (NULL when none
  survives), so the RESTRICT FK never fails the erasure. The eraser only
  inserts the ``erasure_revision_repoints`` row (ids only, with the tombstone
  id); that row's trigger re-points the link and deletes the skipped
  revisions in the same statement, so a link never moves off a revision that
  survives. The other erased revisions are deleted newest ``revision_no``
  first, so a link between two erased revisions never blocks the delete
  either (``migrate_erasure_repoint``).
* Each activity to delete is first marked in ``erasure_activity_marks`` while
  its SnapTrade link still exists (#1637): the ``activities`` delete guard
  requires the mark, so an activity with no source link is never deletable.
* The owner's ``erasure_ledger_anchors`` row (#1637) is read ``FOR UPDATE``
  first: the ledger chain the caller passes must extend it
  (``erasure_ledger.anchor_refusal``), else nothing is erased. It is then moved
  to the chain's tail in the same transaction as the tombstone row. With a
  ``ledger`` the chain is re-read *after* that lock, so two erasures for one
  owner (wizard and re-apply) each compare against, and anchor, the current
  file rather than the chain they appended to. The first anchor of an owner is
  an INSERT: two first erasures racing on it make one fail on the unique key
  (fail closed, ``incomplete``; ``--reapply`` finishes it).

Every statement is parameterised and filters by ``owner_id`` (canonical) or the
binding (mirror). Logs carry counts and error classes only.
"""

# S608: table names are module constants or the validated mirror schema
# (``_IDENT``); every value is a bound parameter.
# ruff: noqa: S608

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..snaptrade_cache.migrate_mirror_erasure import (
    BINDING_TABLES,
    CHILD_TABLES,
    DELETE_ORDER as MIRROR_DELETE_ORDER,
    ERASURES,
    OBSERVATIONS,
)
from . import intervals as _intervals
from ._migrate import (
    MIRROR_DATABASE,
    PORTFOLIO_DATABASE,
    TargetMismatch,
    default_connect,
    resolve_target,
)
from .connector_control import LedgerAnchor, Tombstone
from .erasure import AccountRef, ErasureRefused, ErasureScope
from .erasure_ledger import (
    LedgerError,
    TombstoneLedger,
    anchor_refusal,
    tail_anchor,
)
from .migrate_erasure_era import (
    COLUMN as ERA_COLUMN,
    DEFAULT as ERA_UNPROVEN,
    PROVEN as ERA_PROVEN,
)

LOG = logging.getLogger("portfolio_utils.portfolio_db.erasure_mysql")

ENV_PREFIX = "PDP_ERASER_DB_"
SOURCE = "snaptrade"
CHUNK = 500
_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")
# #1643: the publishers' chain lock row (``publish.snapshots.SQL_LOCK_CHAIN``).
SQL_LOCK_CHAIN_HEAD = (
    "SELECT id FROM canonical_generations WHERE owner_id = %s AND account_id = %s "
    "AND resource = %s ORDER BY generation_no DESC LIMIT 1 FOR UPDATE"
)
# #1658: one chain's in-force intervals (ids, instants and writer labels only),
# for the predecessor walk of the restore; the restore candidate, locked in its
# chain.
SQL_CHAIN_INTERVALS = (
    "SELECT id, generation_id, in_force_from, in_force_to, opened_by "
    f"FROM {_intervals.TABLE} "
    "WHERE owner_id = %s AND account_id = %s AND resource = %s ORDER BY id"
)
SQL_RESTORE_CANDIDATE = (
    "SELECT id, generation_no FROM canonical_generations WHERE owner_id = %s "
    "AND account_id = %s AND resource = %s AND id = %s FOR UPDATE"
)
PRIVACY_SUBJECTS = ("account_snapshots", "activities", "activity_revisions")
# #1683: keyed by revision_id (no id column)
LIFECYCLES = "activity_revision_lifecycles"
DELETE_KEYS = {LIFECYCLES: "revision_id"}
# #1607: header-correction links; every FK cascades (the eraser only counts)
SUPERSESSIONS = "activity_supersessions"
SUPERSESSION_KEYS = (
    ("old_activity_id", "activities"),
    ("new_activity_id", "activities"),
    ("retiring_revision_id", "activity_revisions"),
    ("generation_id", "canonical_generations"),
)
SNAPSHOT_CHILDREN = ("balances", "position_snapshots", "open_lot_snapshots")
# #1751: the tombstone row; ``erasure_era`` (``migrate_erasure_era``) is fixed
# at INSERT (the table's BEFORE UPDATE trigger refuses every change).
SQL_INSERT_TOMBSTONE = (
    "INSERT INTO erasure_tombstones (id, owner_id, provider, binding_id, "
    "secret_ref_sha256, preview_sha256, erased_counts, erased_at, "
    f"{ERA_COLUMN}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def _db_ts(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _chunks(ids: Sequence[Any]) -> Iterable[Sequence[Any]]:
    for i in range(0, len(ids), CHUNK):
        yield ids[i : i + CHUNK]


def _marks(n: int) -> str:
    return ", ".join(["%s"] * n)


def erasure_era(
    cur: Any, owner: str, generations: Sequence[Any], revisions: Sequence[Any]
) -> str:
    """Return the tombstone's ``erasure_era`` (#1751), before the intervals change.

    ``intervals`` only when every generation this erasure deletes has at least
    one in-force interval (each is kept, as an *erased* interval, so as-known-at
    reads see the erasure without the pre-#1643 flag ``p``); ``unproven``
    otherwise, and when revisions are erased with no generation (fail-closed).
    Reads only ``generation_id`` of ``canonical_generation_intervals`` (the
    eraser's existing SELECT); runs before ``intervals.erase_sql`` clears it.
    """
    if revisions and not generations:
        return ERA_UNPROVEN
    placed = 0
    for part in _chunks(list(generations)):
        cur.execute(
            "SELECT COUNT(DISTINCT generation_id) FROM "  # noqa: S608
            f"{_intervals.TABLE} WHERE owner_id = %s "
            f"AND generation_id IN ({_marks(len(part))})",
            (owner, *part),
        )
        row = cur.fetchone()
        placed += int(row[0]) if row and row[0] is not None else 0
    return ERA_PROVEN if placed == len(set(generations)) else ERA_UNPROVEN


@dataclass
class Plan:
    """Ids selected for erasure, per table (ids only, never values)."""

    mirror: dict[str, list[Any]] = field(default_factory=dict)
    payloads: list[Any] = field(default_factory=list)
    canonical: dict[str, list[Any]] = field(default_factory=dict)
    chains: set[tuple[str, str]] = field(default_factory=set)
    accounts: list[str] = field(default_factory=list)
    receipts_to_mark: int = 0
    shared_effective: int = 0
    shared_activities: int = 0
    # (activity, kept revision, erased predecessor, new link or None), #1673
    repoints: list[tuple[Any, Any, Any, Any]] = field(default_factory=list)
    # erased revision -> its supersedes_revision_id (the re-point walks), #1673
    erased_links: dict[Any, Any] = field(default_factory=dict)


def nearest_survivors(
    erased: dict[Any, Any], referrers: Iterable[tuple[Any, Any, Any]]
) -> list[tuple[Any, Any, Any, Any]]:
    """Re-points for kept revisions that supersede an erased one (#1673).

    ``erased`` maps each erased revision id to its own ``supersedes_revision_id``;
    ``referrers`` are ``(activity_id, revision_id, supersedes_revision_id)`` rows
    that name an erased revision. Kept referrers (not erased themselves) get the
    nearest predecessor up the chain that is not erased, or ``None`` when every
    predecessor is erased. Returns ``(activity, revision, from, to)`` sorted.
    """
    out = []
    for activity, rev, sup in referrers:
        if rev in erased or sup not in erased:
            continue
        to, seen = sup, set()
        while to is not None and to in erased:
            if to in seen:  # a cycle cannot be written; refuse rather than loop
                raise RuntimeError("supersedes chain cycle")
            seen.add(to)
            to = erased[to]
        out.append((activity, rev, sup, to))
    return sorted(out, key=lambda r: (str(r[0]), str(r[1])))


def _chain_order(row: Sequence[Any]) -> tuple[Any, bool, Any]:
    """Return an interval row's place in time order (#1775).

    The #1643 triggers let a writer open an interval only at or after the
    chain's latest bound and a ``backfill`` row end only at or before its
    earliest start, so ``in_force_from`` orders the chain even when the
    backfill was inserted after live rows (higher ids). At one instant a
    backfill row comes first, then insert order (writers close and open at
    the same instant, so zero-length intervals chain by id).
    """
    return (row[2], row[4] != "backfill", row[0])


def predecessor_in_force(rows: Sequence[tuple[Any, Any, Any, Any, Any]]) -> Any:
    """Return the generation in force before the erased open interval (#1658).

    ``rows`` are one chain's ``(id, generation_id, in_force_from, in_force_to,
    opened_by)`` interval rows. Starting at the open interval (only when it is
    erased: ``generation_id`` cleared), each step goes to the interval that
    ends where the current one starts and comes before it in time order (the
    latest such row; :func:`_chain_order`, not the id alone, so a backfill
    inserted after live intervals still chains, #1775). Erased intervals are
    walked through; the first one with a generation id is the answer, the
    nearest surviving predecessor (as #1673 re-points revisions). ``None``
    when there is no open erased interval or no surviving predecessor: the
    caller falls back to the newest remaining generation.
    """
    open_rows = [r for r in rows if r[3] is None]
    if len(open_rows) != 1 or open_rows[0][1] is not None:
        return None
    current, seen = open_rows[0], set()
    while True:
        seen.add(current[0])
        before = [
            r
            for r in rows
            if r[3] is not None
            and r[3] == current[2]
            and _chain_order(r) < _chain_order(current)
            and r[0] not in seen
        ]
        if not before:
            return None
        current = max(before, key=_chain_order)
        if current[1] is not None:
            return current[1]


def _ids(cur: Any, sql: str, params: Sequence[Any]) -> list[Any]:
    cur.execute(sql, tuple(params))
    return [r[0] for r in cur.fetchall()]


def _ids_in(cur: Any, sql: str, head: Sequence[Any], ids: Sequence[Any]) -> list[tuple]:
    """Run ``sql`` (ending in ``IN ({marks})``) over ``ids`` in chunks."""
    out: list[tuple] = []
    for part in _chunks(list(ids)):
        cur.execute(sql.format(marks=_marks(len(part))), (*head, *part))
        out += list(cur.fetchall())
    return out


class MySqlErasureStore:
    """:class:`~.erasure.ErasureStore` over ``openbb_portfolio`` + the mirror."""

    def __init__(
        self,
        connect: Callable[[str], Any] | None = None,
        database: str = PORTFOLIO_DATABASE,
        mirror_database: str = MIRROR_DATABASE,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        ledger: TombstoneLedger | None = None,
        *,
        allowed: str = PORTFOLIO_DATABASE,
    ) -> None:
        # ``allowed`` lets the #1686 demo seeder name its synthetic schema up front.
        self.database = resolve_target(database, allowed)
        self.ledger = ledger
        if not _IDENT.match(mirror_database):
            raise ValueError("invalid mirror database name")
        self.mirror = mirror_database
        self._connect = connect or (lambda db: default_connect(db, ENV_PREFIX))
        self.clock = clock

    # -- connection -------------------------------------------------------------
    def _open(self) -> Any:
        conn = self._connect(self.database)
        cur = conn.cursor()
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        if not row or row[0] != self.database:
            conn.close()
            raise TargetMismatch("connected database does not match the target")
        return conn

    def _m(self, table: str) -> str:
        return f"`{self.mirror}`.{table}"

    # -- planning (read) ----------------------------------------------------------
    def _plan(self, cur: Any, owner_id: str, binding_id: str) -> Plan:
        p = Plan()
        self._plan_mirror(cur, binding_id, p)
        self._plan_canonical(cur, owner_id, binding_id, p)
        return p

    def _plan_mirror(self, cur: Any, binding_id: str, p: Plan) -> None:
        m = self._m
        for table in BINDING_TABLES:
            p.mirror[table] = _ids(
                cur, f"SELECT id FROM {m(table)} WHERE binding_id = %s", (binding_id,)
            )
        for table in CHILD_TABLES:
            p.mirror[table] = _ids(
                cur,
                f"SELECT c.id FROM {m(table)} c JOIN {m('source_snapshot_batches')} b "
                "ON b.id = c.batch_id WHERE b.binding_id = %s",
                (binding_id,),
            )
        cur.execute(
            f"SELECT o.id, o.payload_id FROM {m(OBSERVATIONS)} o "
            f"JOIN {m('source_sync_runs')} r ON r.id = o.sync_run_id "
            "WHERE r.binding_id = %s",
            (binding_id,),
        )
        rows = list(cur.fetchall())
        p.mirror[OBSERVATIONS] = [r[0] for r in rows]
        payloads = sorted({r[1] for r in rows})
        shared = {
            r[0]
            for r in _ids_in(
                cur,
                f"SELECT DISTINCT o.payload_id FROM {m(OBSERVATIONS)} o "
                f"JOIN {m('source_sync_runs')} r ON r.id = o.sync_run_id "
                "WHERE r.binding_id <> %s AND o.payload_id IN ({marks})",
                (binding_id,),
                payloads,
            )
        }
        own = [x for x in payloads if x not in shared]
        p.payloads = [
            r[0]
            for r in _ids_in(
                cur,
                f"SELECT id FROM {m('source_payloads')} "
                "WHERE erased_at IS NULL AND id IN ({marks})",
                (),
                own,
            )
        ]

    def _plan_canonical(  # pylint: disable=too-many-locals
        self, cur: Any, owner_id: str, binding_id: str, p: Plan
    ) -> None:
        o = (owner_id,)
        c = p.canonical
        snaps = _ids(
            cur,
            "SELECT id FROM account_snapshots WHERE owner_id = %s AND source_kind = %s",
            (owner_id, SOURCE),
        )
        c["account_snapshots"] = snaps
        for child in SNAPSHOT_CHILDREN:
            c[child] = _ids(
                cur,
                f"SELECT x.id FROM {child} x JOIN account_snapshots s "  # noqa: S608
                "ON s.id = x.snapshot_id AND s.owner_id = x.owner_id "
                "WHERE x.owner_id = %s AND s.source_kind = %s",
                (owner_id, SOURCE),
            )
        cur.execute(
            "SELECT g.id, g.account_id, g.resource FROM canonical_generations g "
            "JOIN ingest_receipts r ON r.id = g.receipt_id AND r.owner_id = g.owner_id "
            "WHERE g.owner_id = %s AND r.source_kind = %s "
            "UNION SELECT g.id, g.account_id, g.resource FROM canonical_generations g "
            "JOIN account_snapshots s ON s.id = g.snapshot_id "
            "AND s.owner_id = g.owner_id WHERE g.owner_id = %s AND s.source_kind = %s",
            (owner_id, SOURCE, owner_id, SOURCE),
        )
        gens = list(cur.fetchall())
        c["canonical_generations"] = sorted({g[0] for g in gens})
        p.chains = {(g[1], g[2]) for g in gens}
        c["realized_lots"] = _ids(
            cur,
            "SELECT rl.id FROM realized_lots rl JOIN canonical_generations g "
            "ON g.id = rl.generation_id AND g.owner_id = rl.owner_id "
            "JOIN ingest_receipts r ON r.id = g.receipt_id AND r.owner_id = g.owner_id "
            "WHERE rl.owner_id = %s AND r.source_kind = %s",
            (owner_id, SOURCE),
        )
        c["source_lineage"] = _ids(
            cur,
            "SELECT id FROM source_lineage WHERE owner_id = %s AND source_kind = %s",
            (owner_id, SOURCE),
        )
        # activities: SnapTrade links, then what only they carried
        cur.execute(
            "SELECT id, activity_id, revision_id FROM activity_source_links "
            "WHERE owner_id = %s AND source_kind = %s",
            (owner_id, SOURCE),
        )
        links = list(cur.fetchall())
        c["activity_source_links"] = [r[0] for r in links]
        touched = sorted({r[1] for r in links})
        kept = _ids_in(
            cur,
            "SELECT activity_id, revision_id FROM activity_source_links "
            "WHERE owner_id = %s AND source_kind <> %s AND activity_id IN ({marks})",
            (owner_id, SOURCE),
            touched,
        )
        shared = {r[0] for r in kept}
        kept_revs = {r[1] for r in kept}
        exclusive = [a for a in touched if a not in shared]
        revs = {
            r[0]
            for r in _ids_in(
                cur,
                "SELECT id FROM activity_revisions WHERE owner_id = %s "
                "AND activity_id IN ({marks})",
                o,
                exclusive,
            )
        }
        revs |= {r[2] for r in links if r[1] in shared and r[2] not in kept_revs}
        revs.discard(None)
        # #1673: links into the erased set; delete newest revision_no first
        chain = {
            r[0]: (r[1], int(r[2]))
            for r in _ids_in(
                cur,
                "SELECT id, supersedes_revision_id, revision_no FROM "
                "activity_revisions WHERE owner_id = %s AND id IN ({marks})",
                o,
                sorted(revs),
            )
        }
        c["activity_revisions"] = sorted(chain, key=lambda r: (-chain[r][1], r))
        p.erased_links = {r: v[0] for r, v in chain.items()}
        p.repoints = nearest_survivors(
            p.erased_links,
            _ids_in(
                cur,
                "SELECT activity_id, id, supersedes_revision_id FROM "
                "activity_revisions WHERE owner_id = %s AND "
                "supersedes_revision_id IN ({marks})",
                o,
                sorted(chain),
            ),
        )
        c[LIFECYCLES] = sorted(
            r[0]
            for r in _ids_in(
                cur,
                f"SELECT revision_id FROM {LIFECYCLES} WHERE owner_id = %s "
                "AND revision_id IN ({marks})",
                o,
                c["activity_revisions"],
            )
        )
        c["activities"] = exclusive
        p.shared_activities = len(shared)
        effective = _ids_in(
            cur,
            "SELECT effective_revision_id FROM activities WHERE owner_id = %s "
            "AND id IN ({marks})",
            o,
            sorted(shared),
        )
        p.shared_effective = sum(1 for r in effective if r[0] in revs)
        tl: set[Any] = set()
        for part in _chunks(exclusive):
            mk = _marks(len(part))
            cur.execute(
                "SELECT id FROM transfer_links WHERE owner_id = %s AND "  # noqa: S608
                f"(out_activity_id IN ({mk}) OR in_activity_id IN ({mk}))",
                (owner_id, *part, *part),
            )
            tl |= {r[0] for r in cur.fetchall()}
        c["transfer_links"] = sorted(tl)
        erased = {
            "account_snapshots": set(snaps),
            "activities": set(exclusive),
            "activity_revisions": set(c["activity_revisions"]),
        }
        cur.execute(
            "SELECT id, subject_table, subject_ref FROM privacy_classifications "
            f"WHERE owner_id = %s AND subject_table IN ({_marks(3)})",
            (owner_id, *PRIVACY_SUBJECTS),
        )
        c["privacy_classifications"] = [
            r[0] for r in cur.fetchall() if r[2] in erased.get(r[1], ())
        ]
        cur.execute(
            "SELECT COUNT(*) FROM ingest_receipts WHERE owner_id = %s "
            "AND source_kind = %s AND status <> 'erased'",
            (owner_id, SOURCE),
        )
        p.receipts_to_mark = int(cur.fetchone()[0])
        accounts = set(
            _ids(
                cur,
                "SELECT DISTINCT account_id FROM account_source_links "
                "WHERE owner_id = %s AND source_kind = %s AND binding_id = %s "
                "AND account_id IS NOT NULL",
                (owner_id, SOURCE, binding_id),
            )
        )
        accounts |= set(
            _ids(
                cur,
                "SELECT DISTINCT account_id FROM account_snapshots "
                "WHERE owner_id = %s AND source_kind = %s",
                (owner_id, SOURCE),
            )
        )
        p.accounts = sorted(accounts)

    # -- ErasureStore -------------------------------------------------------------
    def scope(self, owner_id: str, provider: str, binding_id: str) -> ErasureScope:
        """Return counts only (read, no locks)."""
        del provider
        conn = self._open()
        try:
            cur = conn.cursor()
            p = self._plan(cur, owner_id, binding_id)
            labels = dict(
                _ids_in(
                    cur,
                    "SELECT id, masked_label FROM accounts WHERE owner_id = %s "
                    "AND id IN ({marks})",
                    (owner_id,),
                    p.accounts,
                )
            )
            preserved: dict[str, int] = {}
            for table, sql in (
                (
                    "account_snapshots",
                    "SELECT COUNT(*) FROM account_snapshots WHERE owner_id = %s "
                    "AND source_kind <> %s",
                ),
                (
                    "activity_source_links",
                    "SELECT COUNT(*) FROM activity_source_links WHERE owner_id = %s "
                    "AND source_kind <> %s",
                ),
                (
                    "ingest_receipts",
                    "SELECT COUNT(*) FROM ingest_receipts WHERE owner_id = %s "
                    "AND source_kind <> %s",
                ),
            ):
                cur.execute(sql, (owner_id, SOURCE))
                preserved[table] = int(cur.fetchone()[0])
            preserved["shared_activities_kept"] = p.shared_activities
            conn.commit()
        finally:
            conn.close()
        evidence = {t: len(ids) for t, ids in p.mirror.items() if ids}
        if p.payloads:
            evidence["source_payloads"] = len(p.payloads)
        derived = {t: len(ids) for t, ids in p.canonical.items() if ids}
        if p.receipts_to_mark:
            derived["ingest_receipts_marked_erased"] = p.receipts_to_mark
        if p.shared_effective:
            derived["blocked_shared_activities"] = p.shared_effective
        if p.repoints:
            derived["activity_revisions_repointed"] = len(p.repoints)
        return ErasureScope(
            accounts=tuple(AccountRef(a, str(labels.get(a) or "")) for a in p.accounts),
            evidence=evidence,
            derived=derived,
            preserved=preserved,
        )

    def apply(self, tombstone: Tombstone, chain: Sequence[str]) -> dict[str, int]:
        """Erase the scope, insert the tombstone and anchor ``chain``, one
        transaction (idempotent). ``chain`` is the verified ledger chain that
        holds ``tombstone`` (``TombstoneLedger.append`` / ``state``).
        """
        if not chain:
            raise ErasureRefused("ledger_unanchored")
        owner, binding = tombstone.owner_id, tombstone.binding_id
        conn = self._open()
        try:
            cur = conn.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.begin()
            locked = self._lock_anchor(cur, owner)
            chain = self._fresh_chain(tombstone, chain)
            anchored = self._check_chain(chain, locked)
            counts = self._apply_txn(cur, tombstone, owner, binding)
            self._write_anchor(cur, owner, chain, anchored)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            LOG.warning("erasure rolled back: %s", type(exc).__name__)
            raise
        finally:
            conn.close()
        LOG.info("erasure committed: %d rows", sum(counts.values()))
        return counts

    def anchor(self, owner_id: str, chain: Sequence[str]) -> bool:
        """Write the owner's first anchor (``--anchor`` backfill, #1637).

        Returns ``False`` and writes nothing when an anchor row exists: an
        existing anchor is never moved here. With a ``ledger`` the chain is
        re-read under the lock and must extend ``chain``. A concurrent first
        anchor fails on the unique key (fail closed).
        """
        if not chain:
            raise ErasureRefused("ledger_unanchored")
        conn = self._open()
        try:
            cur = conn.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.begin()
            if self._lock_anchor(cur, owner_id) is not None:
                conn.rollback()
                return False
            if self.ledger is not None:
                try:
                    fresh = self.ledger.chain()
                except LedgerError as exc:
                    raise ErasureRefused(exc.code) from None
                if tuple(fresh[: len(chain)]) != tuple(chain):
                    raise ErasureRefused("ledger_replaced")
                chain = fresh
            self._write_anchor(cur, owner_id, chain, None)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            LOG.warning("anchor rolled back: %s", type(exc).__name__)
            raise
        finally:
            conn.close()
        LOG.info("erasure ledger anchor written (%d entries)", len(chain) - 1)
        return True

    @staticmethod
    def _lock_anchor(cur: Any, owner: str) -> LedgerAnchor | None:
        """Read the owner's anchor ``FOR UPDATE`` (serializes erasures)."""
        cur.execute(
            "SELECT entry_count, tail_sha256 FROM erasure_ledger_anchors "
            "WHERE owner_id = %s FOR UPDATE",
            (owner,),
        )
        row = cur.fetchone()
        return None if row is None else LedgerAnchor(int(row[0]), str(row[1]))

    def _fresh_chain(self, t: Tombstone, chain: Sequence[str]) -> Sequence[str]:
        """Re-read the ledger under the anchor lock (#1637).

        The fresh chain must still extend ``chain`` (the one the caller
        appended to) and hold ``t``; otherwise the file changed underneath and
        nothing is erased. Without a ledger the caller's chain is used.
        """
        if self.ledger is None:
            return chain
        try:
            entries, fresh = self.ledger.state()
        except LedgerError as exc:
            raise ErasureRefused(exc.code) from None
        if tuple(fresh[: len(chain)]) != tuple(chain):
            raise ErasureRefused("ledger_replaced")
        if not any(e.id == t.id for e in entries):
            raise ErasureRefused("ledger_unanchored")
        return fresh

    @staticmethod
    def _check_chain(chain: Sequence[str], db: LedgerAnchor | None) -> int | None:
        """Refuse a chain that does not extend the locked anchor."""
        reason = anchor_refusal(chain, db)
        if reason:
            raise ErasureRefused(reason)
        return None if db is None else db.entry_count

    def _write_anchor(
        self, cur: Any, owner: str, chain: Sequence[str], anchored: int | None
    ) -> None:
        tail = tail_anchor(chain)
        now = _db_ts(self.clock())
        if anchored is None:
            cur.execute(
                "INSERT INTO erasure_ledger_anchors (id, owner_id, entry_count, "
                "tail_sha256, anchored_at) VALUES (%s, %s, %s, %s, %s)",
                (str(uuid.uuid4()), owner, tail.entry_count, tail.tail_sha256, now),
            )
        elif tail.entry_count > anchored:
            cur.execute(
                "UPDATE erasure_ledger_anchors SET entry_count = %s, "
                "tail_sha256 = %s, anchored_at = %s WHERE owner_id = %s",
                (tail.entry_count, tail.tail_sha256, now, owner),
            )

    @staticmethod
    def _mark_activities(cur: Any, owner: str, ids: Sequence[Any]) -> None:
        """Mark the activities to delete while their SnapTrade link exists."""
        marked = {
            r[0]
            for r in _ids_in(
                cur,
                "SELECT activity_id FROM erasure_activity_marks WHERE owner_id = %s "
                "AND activity_id IN ({marks})",
                (owner,),
                ids,
            )
        }
        for activity in ids:
            if activity not in marked:
                cur.execute(
                    "INSERT INTO erasure_activity_marks (id, owner_id, activity_id) "
                    "VALUES (%s, %s, %s)",
                    (str(uuid.uuid4()), owner, activity),
                )

    def _apply_txn(  # pylint: disable=too-many-locals
        self, cur: Any, t: Tombstone, owner: str, binding: str
    ) -> dict[str, int]:
        m = self._m
        cur.execute(
            "SELECT state FROM connector_bindings WHERE id = %s AND owner_id = %s "
            "FOR SHARE",
            (binding, owner),
        )
        row = cur.fetchone()
        if row is not None and row[0] != "disconnected":
            raise ErasureRefused("disconnect_first")
        p = self._plan(cur, owner, binding)
        if p.shared_effective:
            raise ErasureRefused("shared_activity_effective")
        now = _db_ts(self.clock())
        # mirror: mark the binding erased first (the delete triggers check it)
        cur.execute(f"SELECT 1 FROM {m(ERASURES)} WHERE binding_id = %s", (binding,))
        if cur.fetchone() is None:
            cur.execute(
                f"INSERT INTO {m(ERASURES)} (binding_id, tombstone_id, erased_at) "
                "VALUES (%s, %s, %s)",
                (binding, t.id, now),
            )
        counts: dict[str, int] = {}
        shredded = 0
        for part in _chunks(p.payloads):
            cur.execute(
                f"UPDATE {m('source_payloads')} SET ciphertext = '', erased_at = %s "
                f"WHERE erased_at IS NULL AND id IN ({_marks(len(part))})",
                (now, *part),
            )
            shredded += int(cur.rowcount or 0)
        if shredded:
            counts["source_payloads"] = shredded
        for table in MIRROR_DELETE_ORDER:
            n = self._delete(cur, m(table), None, p.mirror.get(table, []))
            if n:
                counts[table] = n
        # #1643: lock each affected chain head first, in sorted order, as the
        # publishers and the rollback do (head, then activity and interval
        # rows), so an erasure never holds an activity mark's FK share lock or
        # an interval lock that a publisher of the chain waits for
        self._lock_chain_heads(cur, owner, p.chains)
        self._mark_activities(cur, owner, p.canonical.get("activities", []))
        # #1751: whether every erased generation's period is recorded, read
        # before the erase below clears the generation ids
        era = erasure_era(
            cur,
            owner,
            p.canonical.get("canonical_generations", []),
            p.canonical.get("activity_revisions", []),
        )
        # #1643: the erased generations' in-force intervals keep their bounds
        # but lose the generation id (an as-of read there answers "erased"),
        # before the delete (the owner-scoped FK refuses it otherwise)
        for part in _chunks(p.canonical.get("canonical_generations", [])):
            cur.execute(_intervals.erase_sql(len(part)), (owner, *part))
        for table in (
            "privacy_classifications",
            "source_lineage",
            "transfer_links",
            "activity_source_links",
            "activity_revisions",
            "activities",
            "realized_lots",
            *SNAPSHOT_CHILDREN,
            "canonical_generations",
            "account_snapshots",
        ):
            n = lifecycles = supersessions = 0
            if table == "activity_revisions":  # #1673: after their links went
                # #1704: their lifecycle rows go by the FK cascade (the eraser
                # has no DELETE there); count what is there now, locked
                lifecycles = self._lifecycle_rows(
                    cur, owner, p.canonical.get(table, [])
                )
                # #1607: so do the supersession links of either side
                supersessions = self._supersession_rows(cur, owner, p.canonical)
                r, n = self._repoint(cur, t, owner, p.repoints, p.erased_links, now)
                if r:
                    counts["activity_revisions_repointed"] = r
            n += self._delete(cur, table, owner, p.canonical.get(table, []))
            if n:
                counts[table] = n
            if lifecycles:
                counts[LIFECYCLES] = lifecycles
            if supersessions:
                counts[SUPERSESSIONS] = supersessions
        # #1734: the restore is dated at the tombstone instant (as the backfill
        # does), not this later clock read: the read API's pre-#1643 flag p
        # needs an interval at or before ``erased_at``, and a later start made
        # an owner with only backfill intervals look erased before #1643
        self._restore_effective(cur, owner, p.chains, _db_ts(t.erased_at))
        cur.execute(
            "UPDATE ingest_receipts SET status = 'erased' WHERE owner_id = %s "
            "AND source_kind = %s AND status <> 'erased'",
            (owner, SOURCE),
        )
        if cur.rowcount:
            counts["ingest_receipts_marked_erased"] = int(cur.rowcount)
        cur.execute(
            "SELECT id FROM erasure_tombstones WHERE owner_id = %s AND binding_id = %s",
            (owner, binding),
        )
        if cur.fetchone() is None:
            cur.execute(
                SQL_INSERT_TOMBSTONE,
                (
                    t.id,
                    owner,
                    t.provider,
                    binding,
                    t.secret_ref_sha256,
                    t.preview_sha256,
                    json.dumps(dict(sorted(counts.items()))),
                    _db_ts(t.erased_at),
                    era,
                ),
            )
        return counts

    @staticmethod
    def _lock_chain_heads(cur: Any, owner: str, chains: set[tuple[str, str]]) -> None:
        """Lock the newest generation of each chain ``FOR UPDATE`` (#1643).

        Same row and order as the publishers' ``SQL_LOCK_CHAIN``, taken before
        any activity mark (its FK share-locks the activity) and any interval
        row, so the "callers hold the chain head lock" rule of
        :mod:`.intervals` holds for erasure too (no lock-order deadlock with a
        CSV publisher of a mixed chain). Needs only the eraser's column SELECT
        and its column UPDATE on ``canonical_generations``.
        """
        for account, resource in sorted(chains):
            cur.execute(SQL_LOCK_CHAIN_HEAD, (owner, account, resource))
            cur.fetchall()

    @staticmethod
    def _lifecycle_rows(cur: Any, owner: str, revisions: Sequence[Any]) -> int:
        """Lock (``FOR SHARE``) and count the lifecycle rows of ``revisions``.

        #1704: deleting the revisions cascades to exactly these rows (a
        revision delete that fails rolls back its cascade and the whole
        erasure), so this is the number the tombstone records. Taken after the
        chain heads, the publisher's lock order; the key column SELECT is the
        only privilege it needs.
        """
        n = 0
        for part in _chunks(list(revisions)):
            cur.execute(
                f"SELECT revision_id FROM {LIFECYCLES} WHERE owner_id = %s "  # noqa: S608
                f"AND revision_id IN ({_marks(len(part))}) FOR SHARE",
                (owner, *part),
            )
            n += len(cur.fetchall())
        return n

    @staticmethod
    def _supersession_rows(
        cur: Any, owner: str, canonical: dict[str, list[Any]]
    ) -> int:
        """Lock (``FOR SHARE``) and count the supersession links to be erased.

        #1607: a link goes by the FK cascade of its old or new activity, its
        retiring revision or its generation, whichever is deleted first, so
        every link naming an erased row is counted once (by its primary key,
        held only here). Taken after the chain heads, like the lifecycles;
        needs column SELECT on the key columns only.
        """
        seen: set[Any] = set()
        for column, table in SUPERSESSION_KEYS:
            for part in _chunks(list(canonical.get(table, []))):
                cur.execute(
                    f"SELECT old_activity_id FROM {SUPERSESSIONS} "  # noqa: S608
                    f"WHERE owner_id = %s AND {column} IN ({_marks(len(part))}) "
                    "FOR SHARE",
                    (owner, *part),
                )
                seen.update(r[0] for r in cur.fetchall())
        return len(seen)

    @staticmethod
    def _repoint(
        cur: Any,
        t: Tombstone,
        owner: str,
        repoints: Sequence[tuple[Any, Any, Any, Any]],
        erased_links: dict[Any, Any],
        now: datetime,
    ) -> tuple[int, int]:
        """Re-point kept links off erased revisions (#1673).

        Inserts one ``erasure_revision_repoints`` row (ids only) per re-point.
        Its ``AFTER INSERT`` trigger re-points the kept link (compare-and-set on
        the old link) and deletes the revisions it skips in the same statement,
        or fails the INSERT. Returns (re-points, revisions deleted by them).
        """
        deleted = 0
        for activity, rev, old, new in repoints:
            cur.execute(
                "INSERT INTO erasure_revision_repoints (id, owner_id, tombstone_id, "
                "activity_id, revision_id, from_revision_id, to_revision_id, "
                "repointed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (str(uuid.uuid4()), owner, t.id, activity, rev, old, new, now),
            )
            skipped = old
            while skipped is not None and skipped != new:
                deleted += 1
                skipped = erased_links.get(skipped)
        return len(repoints), deleted

    @staticmethod
    def _delete(cur: Any, table: str, owner: str | None, ids: Sequence[Any]) -> int:
        # activity_revisions ids come newest revision_no first (#1673): a
        # revision is deleted before the one it supersedes
        order = " ORDER BY revision_no DESC" if table == "activity_revisions" else ""
        n = 0
        # mirror tables come schema-qualified (``_m``); the key is per table name
        key = DELETE_KEYS.get(table.rsplit(".", 1)[-1], "id")
        for part in _chunks(list(ids)):
            if owner is None:  # mirror: ids were selected by binding
                cur.execute(
                    f"DELETE FROM {table} WHERE {key} IN ({_marks(len(part))})",  # noqa: S608
                    tuple(part),
                )
            else:
                cur.execute(
                    f"DELETE FROM {table} WHERE owner_id = %s "  # noqa: S608
                    f"AND {key} IN ({_marks(len(part))}){order}",
                    (owner, *part),
                )
            n += int(cur.rowcount or 0)
        return n

    @staticmethod
    def _restore_effective(
        cur: Any, owner: str, chains: set[tuple[str, str]], now: datetime
    ) -> None:
        """Restore a generation where the erasure left none effective.

        #1658: the generation in force before the erased one
        (:func:`predecessor_in_force`), so an owner rollback the erased
        generation followed stays in force; else the newest remaining one.
        #1643: the chain's open interval (the erased generation's) is closed
        at the erasure instant and the restored generation's interval opened
        there (``erasure_restore``); with nothing left, the chain has no
        generation in force from then on.
        """
        for account, resource in sorted(chains):
            cur.execute(
                "SELECT id FROM canonical_generations WHERE owner_id = %s AND "
                "account_id = %s AND resource = %s AND effective_marker = 1",
                (owner, account, resource),
            )
            if cur.fetchone() is not None:
                continue
            cur.execute(SQL_CHAIN_INTERVALS, (owner, account, resource))
            before = predecessor_in_force(list(cur.fetchall()))
            row = None
            if before is not None:
                cur.execute(SQL_RESTORE_CANDIDATE, (owner, account, resource, before))
                row = cur.fetchone()
            if row is None:
                cur.execute(
                    "SELECT id, generation_no FROM canonical_generations WHERE "
                    "owner_id = %s AND account_id = %s AND resource = %s "
                    "ORDER BY generation_no DESC LIMIT 1 FOR UPDATE",
                    (owner, account, resource),
                )
                row = cur.fetchone()
            if row is not None:
                cur.execute(
                    "UPDATE canonical_generations SET effective_marker = 1, "
                    "superseded_at = NULL WHERE owner_id = %s AND id = %s",
                    (owner, row[0]),
                )
            _intervals.move(
                cur,
                (owner, account, resource),
                now,
                "erasure_restore",
                None if row is None else (row[0], int(row[1])),
                RuntimeError,
            )


def erasure_store_from_env(
    ledger: TombstoneLedger | None = None,
) -> MySqlErasureStore | None:
    """Return the MySQL store when ``PDP_ERASER_DB_USER`` is set, else ``None`` (503).

    ``ledger`` is re-read under the anchor lock in :meth:`MySqlErasureStore.apply`.
    """
    import os  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    if not os.environ.get(f"{ENV_PREFIX}USER"):
        return None
    return MySqlErasureStore(ledger=ledger)
