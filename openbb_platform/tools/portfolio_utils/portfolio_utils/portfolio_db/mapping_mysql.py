"""MySQL :class:`~.mapping.MappingRepository` over ``openbb_portfolio`` (#1611).

Persists the account-mapping engine (FS-016, #1557) in the tables of
``migrate_core``, ``migrate_publication`` and ``migrate_mapping``:

* canonical accounts in ``accounts`` (+ ``account_mapping_profiles`` for the
  account type and opening date);
* link state in ``account_source_links`` (``source_kind = 'snaptrade'`` only;
  open links carry ``active_marker = 1``, closing one sets ``effective_to`` and
  clears the marker, rows are never deleted; read in ``link_seq`` order);
* each decision as a ``reconciliation_decisions`` row (``account_mapping``,
  ``decided_by = 'owner'``, the owner's current policy epoch) plus its detail in
  the append-only ``account_mapping_decisions``; link rows reference it through
  the existing ``decision_id`` foreign key;
* discoveries, rejections and review items in their own tables.

Owner scope: every statement carries ``owner_id = %s`` and every child row
references its parent through ``(owner_id, id)``. Parameterised SQL only; the
target is resolved through :func:`._migrate.resolve_target` (only
``openbb_portfolio``) and each connection checks ``SELECT DATABASE()`` first.

Unit of work: :meth:`MySqlMappingRepository.transaction` binds one connection
(``READ COMMITTED``) to the calling thread; every call inside uses it, and it
commits once or rolls back. :meth:`~MySqlMappingRepository.lock_owner` is the
locking read (``SELECT ... FOR UPDATE`` on the owner's ``connector_bindings``
rows, which exist before any discovery). The engine takes it first in every
decision and discovery pass, so two decisions on one account (or on joint twins) run one after the other and the
second validates against the first's committed result. Outside a unit of work
each call uses its own short connection.

Integrity errors surface as :class:`~.mapping.MappingError` reason codes; the
server message (which can quote values) is dropped. Needs the
``pdp_owner_control`` grants (``privileges.md``, ``migrate_mapping``).
Datetimes are stored as naive UTC. ``account_ref`` handles and the HMAC key stay
outside: only the institution reference digest is stored. Never imports the
``snaptrade`` adapter.

Production wiring: :func:`mapping_engine_from_env` returns an engine over this
repository when ``PDP_PORTFOLIO_DB_USER`` and ``..._PASSWORD`` are set and
``None`` otherwise, so callers fail closed (the review answers 503).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any

from ._migrate import (
    DEFAULT_ENV_PREFIX,
    PORTFOLIO_DATABASE,
    TargetMismatch,
    default_connect,
    resolve_target,
)
from .mapping import (
    CanonicalAccount,
    DiscoveredAccount,
    Evidence,
    MappingDecision,
    MappingEngine,
    MappingError,
    MatchSuggestion,
    Rejection,
    ReviewItem,
    SourceLink,
)
from .migrate_mapping import DISCOVERY_REFRESH_COLUMNS

logger = logging.getLogger(__name__)

HOUSEHOLD_ENV = "PDP_MAPPING_HOUSEHOLD_ID"
SOURCE_KIND = "snaptrade"
DISCREPANCY_CLASS = "account_mapping"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DUPLICATE, _NO_PARENT, _TOO_LONG = 1062, 1452, 1406
_TRANSLATED = ("IntegrityError", "DataError")

_ACCOUNT_SQL = (
    "SELECT a.id, a.owner_id, a.household_id, a.account_kind, a.institution, "
    "a.masked_label, a.base_currency, p.account_type, p.opening_date, a.lifecycle "
    "FROM accounts a LEFT JOIN account_mapping_profiles p "
    "ON p.owner_id = a.owner_id AND p.account_id = a.id "
    "WHERE a.owner_id = %s ORDER BY a.created_at, a.id"
)
_DISCOVERY_COLS = (
    "binding_id, provider_account_id, connection_id, institution_name, "
    "masked_number, account_type, category, status, opening_date, "
    "institution_ref, currency"
)
_LINK_COLS = (
    "id, owner_id, account_id, source_key, binding_id, remote_account_id, "
    "link_state, decision_id, effective_from, effective_to"
)
_ITEM_COLS = (
    "id, owner_id, source_key, kind, suggestions, opened_at, status, "
    "related_source_key, predecessor_source_key, resolved_by_decision_id"
)
_DECISION_COLS = (
    "id, owner_id, source_key, action, decided_by, decided_at, "
    "target_account_id, review_item_id, evidence"
)


def _db_ts(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _py_ts(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _py_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    return value


def _errno(exc: BaseException) -> int | None:
    args = getattr(exc, "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def _evidence_json(evidence: Sequence[Evidence]) -> str:
    return json.dumps([[e.field, e.matched, e.strength] for e in evidence])


def _evidence(raw: Any) -> tuple[Evidence, ...]:
    data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    return tuple(Evidence(f, matched, strength) for f, matched, strength in data or ())


def _suggestions_json(suggestions: Sequence[MatchSuggestion]) -> str:
    return json.dumps(
        [
            {
                "account_id": s.account_id,
                "evidence": [[e.field, e.matched, e.strength] for e in s.evidence],
            }
            for s in suggestions
        ]
    )


def _suggestions(raw: Any) -> tuple[MatchSuggestion, ...]:
    data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    return tuple(
        MatchSuggestion(s["account_id"], _evidence(s["evidence"])) for s in data or ()
    )


class MySqlMappingRepository:
    """:class:`~.mapping.MappingRepository` backed by ``openbb_portfolio``."""

    def __init__(
        self,
        connect: Callable[[str], Any] = default_connect,
        database: str = PORTFOLIO_DATABASE,
    ) -> None:
        """Bind the connection factory; only ``openbb_portfolio`` is accepted."""
        self.database = resolve_target(database)
        self._connect = connect
        self._local = threading.local()

    # ---- connections and units of work ------------------------------------

    def _open(self) -> Any:
        conn = self._connect(self.database)
        try:
            cur = conn.cursor()
            cur.execute("SELECT DATABASE()")
            row = cur.fetchone()
            if not row or row[0] != self.database:
                raise TargetMismatch("connected database does not match the target")
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.commit()
        except BaseException:
            conn.close()
            raise
        return conn

    def _current(self) -> Any:
        return getattr(self._local, "conn", None)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One connection for the block: commit once, or roll back on error."""
        if self._current() is not None:  # joins the open unit of work
            yield
            return
        conn = self._open()
        conn.begin()
        self._local.conn = conn
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            self._local.conn = None
            conn.close()

    def _run(self, work: Callable[[Any], Any]) -> Any:
        conn = self._current()
        if conn is not None:
            return work(conn.cursor())
        conn = self._open()
        try:
            result = work(conn.cursor())
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _rows(self, sql: str, params: tuple[Any, ...]) -> list[Any]:
        def work(cur: Any) -> list[Any]:
            cur.execute(sql, params)
            return list(cur.fetchall())

        return self._run(work)

    def lock_owner(self, owner_id: str) -> None:
        """Locking read on the owner's connector bindings (until commit/rollback).

        Bindings exist before any discovery (foreign key), so the lock holds
        even on an owner's first discovery pass.
        """
        conn = self._current()
        if conn is None:
            raise MappingError("lock_needs_transaction")
        conn.cursor().execute(
            "SELECT id FROM connector_bindings WHERE owner_id = %s FOR UPDATE",
            (owner_id,),
        )

    # ---- accounts -----------------------------------------------------------

    def add_account(self, account: CanonicalAccount) -> None:
        """Insert a canonical account and its mapping profile."""

        def work(cur: Any) -> None:
            cur.execute(
                "INSERT INTO accounts (id, owner_id, household_id, account_kind, "
                "institution, masked_label, base_currency, lifecycle) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    account.id,
                    account.owner_id,
                    account.household_id,
                    account.account_kind,
                    account.institution,
                    account.masked_label,
                    account.base_currency,
                    account.lifecycle,
                ),
            )
            cur.execute(
                "INSERT INTO account_mapping_profiles (owner_id, account_id, "
                "account_type, opening_date) VALUES (%s, %s, %s, %s)",
                (
                    account.owner_id,
                    account.id,
                    account.account_type,
                    account.opening_date,
                ),
            )

        self._write(work, {_DUPLICATE: "account_exists"})

    def list_accounts(self, owner_id: str) -> Sequence[CanonicalAccount]:
        """Owner's canonical accounts (any source), with mapping attributes."""
        return tuple(
            CanonicalAccount(
                id=r[0],
                owner_id=r[1],
                household_id=r[2],
                account_kind=r[3],
                institution=r[4],
                masked_label=r[5],
                base_currency=r[6],
                account_type=r[7],
                opening_date=_py_date(r[8]),
                lifecycle=r[9],
            )
            for r in self._rows(_ACCOUNT_SQL, (owner_id,))
        )

    # ---- discoveries and rejections -----------------------------------------

    def add_discovery(self, owner_id: str, rec: DiscoveredAccount) -> None:
        """Insert, or refresh in place (same owner and source key)."""
        updates = ", ".join(f"{c} = new.{c}" for c in DISCOVERY_REFRESH_COLUMNS)

        def work(cur: Any) -> None:
            cur.execute(
                f"INSERT INTO account_discoveries (id, owner_id, source_key, "  # noqa: S608
                f"{_DISCOVERY_COLS}) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) AS new "
                f"ON DUPLICATE KEY UPDATE {updates}",
                (
                    str(uuid.uuid4()),
                    owner_id,
                    rec.source_key,
                    rec.binding_id,
                    rec.provider_account_id,
                    rec.connection_id,
                    rec.institution_name,
                    rec.masked_number,
                    rec.account_type,
                    rec.category,
                    rec.status,
                    rec.opening_date,
                    rec.institution_ref,
                    rec.currency,
                ),
            )

        self._write(work, {})

    def list_discoveries(self, owner_id: str) -> Sequence[DiscoveredAccount]:
        """Owner's discoveries in first-seen order."""
        return tuple(
            DiscoveredAccount(
                binding_id=r[0],
                provider_account_id=r[1],
                connection_id=r[2],
                institution_name=r[3],
                masked_number=r[4],
                account_type=r[5],
                category=r[6],
                status=r[7],
                opening_date=_py_date(r[8]),
                institution_ref=r[9],
                currency=r[10],
            )
            for r in self._rows(
                f"SELECT {_DISCOVERY_COLS} FROM account_discoveries "  # noqa: S608
                "WHERE owner_id = %s ORDER BY seq",
                (owner_id,),
            )
        )

    def add_rejection(self, owner_id: str, rej: Rejection) -> None:
        """Record an out-of-scope account (reason code only)."""
        self._write(
            lambda cur: cur.execute(
                "INSERT INTO account_discovery_rejections (id, owner_id, "
                "source_key, provider_account_id, reason) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    str(uuid.uuid4()),
                    owner_id,
                    rej.source_key,
                    rej.provider_account_id,
                    rej.reason,
                ),
            ),
            {},
        )

    def list_rejections(self, owner_id: str) -> Sequence[Rejection]:
        """Owner's rejections in order."""
        return tuple(
            Rejection(r[0], r[1], r[2])
            for r in self._rows(
                "SELECT source_key, provider_account_id, reason FROM "
                "account_discovery_rejections WHERE owner_id = %s ORDER BY seq",
                (owner_id,),
            )
        )

    # ---- links ----------------------------------------------------------------

    def add_link(self, link: SourceLink) -> None:
        """Insert a link row (open links carry ``active_marker = 1``)."""
        self._write(
            lambda cur: cur.execute(
                "INSERT INTO account_source_links (id, owner_id, account_id, "
                "source_kind, binding_id, remote_account_id, source_key, "
                "link_state, decision_id, effective_from, effective_to, "
                "active_marker) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    link.id,
                    link.owner_id,
                    link.account_id,
                    SOURCE_KIND,
                    link.binding_id,
                    link.remote_account_id,
                    link.source_key,
                    link.link_state,
                    link.decision_id,
                    _db_ts(link.effective_from),
                    _db_ts(link.effective_to),
                    1 if link.effective_to is None else None,
                ),
            ),
            {_DUPLICATE: "link_conflict"},
        )

    def close_link(
        self, owner_id: str, link_id: str, effective_to: datetime, state: str
    ) -> None:
        """Close one of the owner's links (history kept, never deleted)."""
        where = "WHERE owner_id = %s AND id = %s AND source_kind = 'snaptrade'"

        def work(cur: Any) -> None:
            cur.execute(
                "UPDATE account_source_links SET effective_to = %s, "  # noqa: S608
                f"link_state = %s, active_marker = NULL {where}",
                (_db_ts(effective_to), state, owner_id, link_id),
            )
            if cur.rowcount == 0:
                cur.execute(
                    f"SELECT 1 FROM account_source_links {where}",  # noqa: S608
                    (owner_id, link_id),
                )
                if cur.fetchone() is None:
                    raise MappingError("link_not_found")

        self._write(work, {})

    def list_links(self, owner_id: str) -> Sequence[SourceLink]:
        """Owner's SnapTrade link rows, history included, in insertion order."""
        return tuple(
            SourceLink(
                id=r[0],
                owner_id=r[1],
                account_id=r[2],
                source_key=r[3],
                binding_id=r[4],
                remote_account_id=r[5],
                link_state=r[6],
                decision_id=r[7],
                effective_from=_py_ts(r[8]),  # type: ignore[arg-type]
                effective_to=_py_ts(r[9]),
            )
            for r in self._rows(
                f"SELECT {_LINK_COLS} FROM account_source_links "  # noqa: S608
                "WHERE owner_id = %s AND source_kind = 'snaptrade' ORDER BY link_seq",
                (owner_id,),
            )
        )

    # ---- review items ---------------------------------------------------------

    def add_review_item(self, item: ReviewItem) -> None:
        """Insert a review item (suggestions: account ids and evidence only)."""
        self._write(
            lambda cur: cur.execute(
                f"INSERT INTO account_review_items ({_ITEM_COLS}) VALUES "  # noqa: S608
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    item.id,
                    item.owner_id,
                    item.source_key,
                    item.kind,
                    _suggestions_json(item.suggestions),
                    _db_ts(item.created_at),
                    item.status,
                    item.related_source_key,
                    item.predecessor_source_key,
                    item.resolved_by_decision_id,
                ),
            ),
            {_DUPLICATE: "review_item_exists"},
        )

    def resolve_review_item(
        self, owner_id: str, item_id: str, decision_id: str
    ) -> None:
        """Mark one of the owner's review items resolved by a decision."""

        def work(cur: Any) -> None:
            cur.execute(
                "UPDATE account_review_items SET status = 'resolved', "
                "resolved_by_decision_id = %s "
                "WHERE owner_id = %s AND id = %s AND status = 'open'",
                (decision_id, owner_id, item_id),
            )
            if cur.rowcount == 0:
                cur.execute(
                    "SELECT 1 FROM account_review_items "
                    "WHERE owner_id = %s AND id = %s",
                    (owner_id, item_id),
                )
                if cur.fetchone() is None:
                    raise MappingError("review_item_not_found")
                raise MappingError("review_item_resolved")

        self._write(work, {})

    def list_review_items(self, owner_id: str) -> Sequence[ReviewItem]:
        """Owner's review items in order."""
        return tuple(
            ReviewItem(
                id=r[0],
                owner_id=r[1],
                source_key=r[2],
                kind=r[3],
                suggestions=_suggestions(r[4]),
                created_at=_py_ts(r[5]),  # type: ignore[arg-type]
                status=r[6],
                related_source_key=r[7],
                predecessor_source_key=r[8],
                resolved_by_decision_id=r[9],
            )
            for r in self._rows(
                f"SELECT {_ITEM_COLS} FROM account_review_items "  # noqa: S608
                "WHERE owner_id = %s ORDER BY seq",
                (owner_id,),
            )
        )

    # ---- decisions ------------------------------------------------------------

    def append_decision(self, decision: MappingDecision) -> None:
        """Append a decision: reconciliation row (owner, current epoch) + detail."""
        if decision.decided_by != "owner":
            raise MappingError("owner_decision_required")
        outcome = "rejected" if decision.action == "exclude" else "accepted"
        at = _db_ts(decision.decided_at)

        def work(cur: Any) -> None:
            cur.execute(
                "SELECT COALESCE(MAX(epoch), 0) FROM policy_epochs WHERE owner_id = %s",
                (decision.owner_id,),
            )
            row = cur.fetchone()
            epoch = int(row[0]) if row else 0
            cur.execute(
                "INSERT INTO reconciliation_decisions (id, owner_id, candidate_ref, "
                "compared_source_kind, discrepancy_class, outcome, decided_by, "
                "decided_at, policy_epoch) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'owner', %s, %s)",
                (
                    decision.id,
                    decision.owner_id,
                    decision.source_key,
                    SOURCE_KIND,
                    DISCREPANCY_CLASS,
                    outcome,
                    at,
                    epoch,
                ),
            )
            cur.execute(
                f"INSERT INTO account_mapping_decisions ({_DECISION_COLS}) "  # noqa: S608
                "VALUES (%s, %s, %s, %s, 'owner', %s, %s, %s, %s)",
                (
                    decision.id,
                    decision.owner_id,
                    decision.source_key,
                    decision.action,
                    at,
                    decision.target_account_id,
                    decision.review_item_id,
                    _evidence_json(decision.evidence),
                ),
            )

        self._write(work, {_DUPLICATE: "decision_exists"})

    def list_decisions(self, owner_id: str) -> Sequence[MappingDecision]:
        """Owner's decisions in append order."""
        return tuple(
            MappingDecision(
                id=r[0],
                owner_id=r[1],
                source_key=r[2],
                action=r[3],
                decided_by=r[4],
                decided_at=_py_ts(r[5]),  # type: ignore[arg-type]
                target_account_id=r[6],
                review_item_id=r[7],
                evidence=_evidence(r[8]),
            )
            for r in self._rows(
                f"SELECT {_DECISION_COLS} FROM account_mapping_decisions "  # noqa: S608
                "WHERE owner_id = %s ORDER BY seq",
                (owner_id,),
            )
        )

    # ---- helpers --------------------------------------------------------------

    def _write(self, work: Callable[[Any], Any], reasons: Mapping[int, str]) -> None:
        """Run a write; integrity errors become reason codes (no values).

        A missing parent row (owner, household, binding, account or decision of
        this owner) is ``reference_not_found``, an over-long value (e.g. an
        institution name wider than ``accounts.institution``) ``value_too_long``;
        ``reasons`` adds per-call codes.
        """
        try:
            self._run(work)
        except MappingError:
            raise
        except Exception as exc:
            defaults = {_NO_PARENT: "reference_not_found", _TOO_LONG: "value_too_long"}
            reason = {**defaults, **reasons}.get(_errno(exc) or -1)
            if reason is None or type(exc).__name__ not in _TRANSLATED:
                raise
            raise MappingError(reason) from None


def mapping_engine_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    connect: Callable[[str], Any] | None = None,
) -> MappingEngine | None:
    """Return the production engine over MySQL, or ``None`` (fail closed).

    Needs ``PDP_PORTFOLIO_DB_USER`` and ``PDP_PORTFOLIO_DB_PASSWORD`` (the
    ``pdp_owner_control`` account that the control plane already uses;
    ``..._HOST``/``..._PORT`` optional). ``PDP_MAPPING_HOUSEHOLD_ID`` (a UUID)
    sets the household for ``include_new`` when the request names none. Nothing
    connects here; a malformed household returns ``None``.
    """
    env = os.environ if environ is None else environ
    prefix = DEFAULT_ENV_PREFIX
    if not (env.get(f"{prefix}USER") and env.get(f"{prefix}PASSWORD")):
        return None
    household = (env.get(HOUSEHOLD_ENV) or "").strip().lower() or None
    if household is not None and not _UUID.fullmatch(household):
        logger.warning("account mapping: %s is not a UUID; disabled", HOUSEHOLD_ENV)
        return None
    repo = MySqlMappingRepository(connect=connect or default_connect)
    return MappingEngine(repo, default_household_id=household)
