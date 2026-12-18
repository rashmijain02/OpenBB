"""Status-only summary of the portfolio data platform for MCP (#1690).

Parity audit section 6 item 2; owner rule (#1689): MCP gets status only. This
module answers "is the connector healthy, how fresh and how complete is the
published data" with **no fact**: no amount, symbol, quantity, account or owner
identifier, account label or institution, and no date of a consent. Derived
analytics count as private and are not computed here either.

It reads through the read API's own ``pdp_reader`` path
(:class:`~.settings.ReaderSettings`, ``PDP_PORTFOLIO_DB_*``; owner bound by
``PDP_READ_API_OWNER_ID``) and the read API's transaction handling
(:class:`~.repository.PortfolioReadRepository`: one read-only, consistent
snapshot, failures become :class:`~.errors.Unavailable` with no driver text).
Every statement is an owner-scoped aggregate ``SELECT``; no id, label or value
column is selected.

Vocabulary is shared, not restated:

* freshness classes come from :mod:`..freshness` (#1691), computed per
  effective generation exactly as the read API does (``retrieved_at`` or else
  ``published_at``), and the summary reports the most severe class;
* per-resource ``cache_states`` bucket accounts by the read API envelope's
  ``cache_state`` (``hit``, ``stale``, ``miss``); a ``verified-empty``
  generation is reported as a ``hit`` and ``complete_empty`` as ``complete``,
  so the summary never shows that an account holds nothing (#1736);
* every coverage count is a :data:`COUNT_BUCKETS` bucket (``"0"`` or
  ``"1+"``), never an exact number, so comparing resources does not reveal
  how many accounts are of which kind (#1736);
* ``warnings[]`` use the envelope's codes (``rolled_back``,
  ``incomplete_generation``, ``legacy_unverified``, ``stale``,
  ``stale_escalated``) with the fixed :data:`WARNING_MESSAGES`;
* ``blocked`` / ``blocked_reason`` come from :meth:`ConnectorControl.gate`,
  the gate the worker and the wizard use; the reason is one of
  :data:`BLOCKED_REASONS`.

``configured`` says a connector binding row exists, ``connection_state`` is
that row's state (``unconfigured`` when there is no row), and ``blocked`` is
the shared gate's verdict. A binding still in its DDL default state therefore
reads ``configured=True``, ``connection_state="unconfigured"``, and is blocked
only if the gate blocks it (with active consent it does not; #1736).

``pending_approvals`` counts connector bindings waiting on an owner approval
(consent or account mapping). Per-account mapping review items and
reconciliation reviews live in tables ``pdp_reader`` cannot read, so they are
not counted. ``erasure_fence`` is ``active`` when the owner has at least one
erasure tombstone (publication and reconnect of an erased binding are refused)
and ``None`` when the tombstones cannot be read. The number of tombstones is
not reported (#1736).

Fails closed: missing or refused settings or owner give
``availability="not_configured"`` without connecting; a store failure or any
unexpected error gives ``availability="unavailable"``. Neither carries
exception text, hosts or identifiers.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from .. import freshness
from ..connector_control import (
    BLOCKING_STATES,
    Binding,
    ConnectorControl,
    ConsentRecord,
    ControlSnapshot,
)
from . import codec
from .errors import ReadApiError
from .repository import PortfolioReadRepository
from .service import SUPPORTED_KINDS
from .settings import ReaderConfigError, ReaderSettings

LOG = logging.getLogger(__name__)

#: Same owner binding as the read API router (``router.OWNER_ENV``).
OWNER_ENV = "PDP_READ_API_OWNER_ID"
PROVIDER = "snaptrade"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

AVAILABLE, NOT_CONFIGURED, UNAVAILABLE = "available", "not_configured", "unavailable"
AVAILABILITY = (AVAILABLE, NOT_CONFIGURED, UNAVAILABLE)
#: ``connector_bindings.state`` plus ``unconfigured`` (no binding).
CONNECTION_STATES = (
    "unconfigured",
    "consent_required",
    "awaiting_owner_link",
    "discovered",
    "mapping_required",
    "ready",
    "disabled",
    "reconnect_required",
    "verifying",
    "paused",
    "disconnected",
)
#: Binding states that wait on an owner approval (consent or mapping).
PENDING_APPROVAL_STATES = (
    "consent_required",
    "awaiting_owner_link",
    "discovered",
    "mapping_required",
)
CONSENT_STATES = ("active", "expired", "invalid", "revoked", "none")
#: Every reason :meth:`ConnectorControl.gate` can give (#1736: a closed set).
BLOCKED_REASONS = (
    "unsupported_provider",
    "unconfigured",
    "wrong_owner",
    *sorted(BLOCKING_STATES),
    "consent_required",
    "consent_invalid",
    "consent_expired",
)
#: Coverage counts are reported as buckets only (#1736).
COUNT_BUCKETS = ("0", "1+")
ERASURE_FENCES = ("active", "none")
#: Resources reported (orders are capability-gated, D6, and never published).
RESOURCES = tuple(r for r, kinds in SUPPORTED_KINDS.items() if kinds)
#: Read API envelope ``cache_state`` words bucketed per resource
#: (``verified-empty`` is reported as ``hit``, #1736).
CACHE_STATES = ("hit", "stale", "miss")
#: ``account_snapshots.completeness`` plus ``not_recorded`` (activities);
#: ``complete_empty`` is reported as ``complete`` (#1736).
COMPLETENESS = (
    "complete",
    "partial",
    "legacy_unverified",
    "not_recorded",
)
_STALE_SUBJECT = "accepted generation"
#: Warning codes and their fixed messages, in the envelope's order (#1736).
_WARNINGS: dict[str, str] = {
    "rolled_back": "owner rollback: an earlier accepted generation is in force",
    "incomplete_generation": "generation is partial",
    "legacy_unverified": "legacy import, unverified",
    **{
        w["code"]: w["message"]
        for w in freshness.stale_warnings(freshness.ESCALATE, subject=_STALE_SUBJECT)
    },
}
WARNING_CODES = tuple(_WARNINGS)
WARNING_MESSAGES = tuple(_WARNINGS.values())
#: Top-level keys of every summary, available or not.
STATUS_FIELDS = (
    "availability",
    "provider",
    "read_only",
    "configured",
    "connection_state",
    "blocked",
    "blocked_reason",
    "policy_epoch",
    "consent_state",
    "pending_approvals",
    "freshness",
    "last_successful_retrieval_at",
    "last_publication_at",
    "rolled_back",
    "erasure_fence",
    "coverage",
    "warnings",
)

# Statements are constant text; every value is a %s parameter.
# ruff: noqa: S608
_PENDING_IN = ", ".join(f"'{s}'" for s in PENDING_APPROVAL_STATES)
STATUS_QUERIES: dict[str, str] = {
    "owner": "SELECT o.status FROM owners o WHERE o.owner_id = %s AND o.id = %s",
    "binding": "SELECT b.state FROM connector_bindings b "
    "WHERE b.owner_id = %s AND b.provider = %s ORDER BY b.id LIMIT 1",
    # newest active consent first, else the newest revoked one
    "consent": "SELECT c.approved_at, c.revoked_at FROM consent_policies c "
    "WHERE c.owner_id = %s AND c.provider = %s "
    "ORDER BY (c.revoked_at IS NULL) DESC, c.approved_at DESC LIMIT 1",
    "epoch": "SELECT COALESCE(MAX(e.epoch), 0) AS epoch FROM policy_epochs e "
    "WHERE e.owner_id = %s",
    "pending_bindings": "SELECT COUNT(b.id) AS n FROM connector_bindings b "
    f"WHERE b.owner_id = %s AND b.state IN ({_PENDING_IN})",
    "accounts": "SELECT a.account_kind, COUNT(a.id) AS n FROM accounts a "
    "WHERE a.owner_id = %s AND a.lifecycle <> 'excluded' GROUP BY a.account_kind",
    # one row per effective generation; ``newer_published`` as in the read API
    # (#1640: a newer published generation means an owner rollback)
    "generations": "SELECT a.account_kind, g.resource, s.completeness, "
    "s.observed_at AS retrieved_at, g.published_at, "
    "(SELECT COUNT(n.id) FROM canonical_generations n WHERE n.owner_id = %s "
    "AND n.owner_id = g.owner_id AND n.account_id = g.account_id "
    "AND n.resource = g.resource AND n.generation_no > g.generation_no) "
    "AS newer_published "
    "FROM canonical_generations g JOIN accounts a ON a.owner_id = %s "
    "AND a.owner_id = g.owner_id AND a.id = g.account_id "
    "LEFT JOIN account_snapshots s ON s.owner_id = %s "
    "AND s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 "
    "AND a.lifecycle <> 'excluded'",
    # pdp_reader holds column SELECT (owner_id, erased_at) only (#1653)
    "erasure_tombstones": "SELECT COUNT(t.erased_at) AS n FROM erasure_tombstones t "
    "WHERE t.owner_id = %s",
}


class StatusSession:
    """Owner-scoped aggregate reads on the read API's read-only cursor."""

    def __init__(self, cursor: Any) -> None:
        """Bind the DB-API cursor of the open transaction."""
        self._cur = cursor

    def _rows(self, name: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        self._cur.execute(STATUS_QUERIES[name], args)
        cols = [d[0] for d in self._cur.description or ()]
        return [dict(zip(cols, row)) for row in self._cur.fetchall()]

    def _scalar(self, name: str, args: tuple[Any, ...]) -> Any:
        rows = self._rows(name, args)
        return next(iter(rows[0].values())) if rows else None

    def owner_active(self, owner_id: str) -> bool:
        """Return True when the owner row exists and is active."""
        return self._scalar("owner", (owner_id, owner_id)) == "active"

    def binding_state(self, owner_id: str, provider: str) -> str | None:
        """State of the owner's binding for ``provider`` (None: no binding)."""
        return self._scalar("binding", (owner_id, provider))

    def consent(
        self, owner_id: str, provider: str
    ) -> tuple[datetime, datetime | None] | None:
        """``(approved_at, revoked_at)`` of the deciding consent row, or None."""
        rows = self._rows("consent", (owner_id, provider))
        return (rows[0]["approved_at"], rows[0]["revoked_at"]) if rows else None

    def policy_epoch(self, owner_id: str) -> int:
        """Return the owner's current policy epoch (0 before any change)."""
        return int(self._scalar("epoch", (owner_id,)) or 0)

    def pending_bindings(self, owner_id: str) -> int:
        """Bindings waiting on an owner approval."""
        return int(self._scalar("pending_bindings", (owner_id,)) or 0)

    def account_kinds(self, owner_id: str) -> dict[str, int]:
        """Non-excluded account counts by kind."""
        rows = self._rows("accounts", (owner_id,))
        return {str(r["account_kind"]): int(r["n"]) for r in rows}

    def generations(self, owner_id: str) -> list[dict[str, Any]]:
        """Effective generations: kind, resource, completeness, instants."""
        return self._rows("generations", (owner_id,) * 4)

    def erasure_tombstones(self, owner_id: str) -> int | None:
        """Tombstone count, or None when the reader cannot see them."""
        try:
            return int(self._scalar("erasure_tombstones", (owner_id,)) or 0)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            LOG.warning("pdp status: tombstones unreadable (%s)", type(exc).__name__)
            return None


class _SnapshotRepo:  # pylint: disable=too-few-public-methods
    """Hands :meth:`ConnectorControl.gate` the snapshot read in this session."""

    def __init__(self, snapshot: ControlSnapshot) -> None:
        self._snapshot = snapshot

    def gate_snapshot(self, owner_id: str, provider: str) -> ControlSnapshot:
        """Return the prepared snapshot (owner and provider already applied)."""
        del owner_id, provider
        return self._snapshot


def _gate(owner_id, binding_state, consent, epoch, now):
    binding = (
        Binding("", owner_id, PROVIDER, binding_state)
        if binding_state is not None
        else None
    )
    active = None
    if consent is not None and consent[1] is None:
        active = ConsentRecord(
            id="",
            owner_id=owner_id,
            provider=PROVIDER,
            policy_version="",
            approved_resources=(),
            approved_at=consent[0],
        )
    control = ConnectorControl(
        _SnapshotRepo(ControlSnapshot(epoch, binding, active)),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]  # the gate never touches the queue
        clock=lambda: now.replace(tzinfo=timezone.utc),
    )
    return control.gate(owner_id, PROVIDER)


_CONSENT_BY_REASON = {
    None: "active",
    "consent_expired": "expired",
    "consent_invalid": "invalid",
}


def _consent_state(owner_id, consent, now) -> str:
    """Consent verdict of the shared gate, independent of the binding state."""
    if consent is None:
        return "none"
    if consent[1] is not None:
        return "revoked"
    verdict = _gate(owner_id, "ready", consent, 0, now)
    return _CONSENT_BY_REASON.get(verdict.reason, "none")


def _severity(state: str) -> int:
    return freshness.STATES.index(state)


def _worst(states: list[str]) -> str:
    return max(states, key=_severity) if states else freshness.UNKNOWN


def _bucket(count: int) -> str:
    return COUNT_BUCKETS[1] if count > 0 else COUNT_BUCKETS[0]


def empty_status(availability: str) -> dict[str, Any]:
    """Return a fail-closed summary: every key present, nothing reported."""
    out: dict[str, Any] = dict.fromkeys(STATUS_FIELDS)
    out.update(
        availability=availability,
        provider=PROVIDER,
        read_only=True,
        coverage=[],
        warnings=[],
    )
    return out


class StatusService:  # pylint: disable=too-few-public-methods
    """Builds the status summary from one read-only session."""

    def __init__(
        self, repository: Any, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        """``clock`` returns naive UTC now (stored instants are naive UTC)."""
        self._repo = repository
        self._clock = clock or (lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def status(self, owner_id: str) -> dict[str, Any]:
        """Return the summary; never raises and never returns exception text."""
        try:
            with self._repo.session() as s:
                return self._read(s, owner_id)
        except ReadApiError:
            return empty_status(UNAVAILABLE)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            LOG.warning("pdp status read failed (%s)", type(exc).__name__)
            return empty_status(UNAVAILABLE)

    def _read(self, s: Any, owner_id: str) -> dict[str, Any]:
        if not s.owner_active(owner_id):
            return empty_status(NOT_CONFIGURED)
        now = self._clock()
        state = s.binding_state(owner_id, PROVIDER)
        consent = s.consent(owner_id, PROVIDER)
        epoch = s.policy_epoch(owner_id)
        gate = _gate(owner_id, state, consent, epoch, now)
        tombstones = s.erasure_tombstones(owner_id)
        coverage, overall, flags = self._coverage(
            s.account_kinds(owner_id), s.generations(owner_id), now
        )
        out = empty_status(AVAILABLE)
        out.update(
            configured=state is not None,
            connection_state=state if state is not None else "unconfigured",
            blocked=not gate.allowed,
            blocked_reason=gate.reason,
            policy_epoch=epoch,
            consent_state=_consent_state(owner_id, consent, now),
            pending_approvals=s.pending_bindings(owner_id),
            freshness=overall["freshness"],
            last_successful_retrieval_at=codec.instant(overall["retrieved_at"]),
            last_publication_at=codec.instant(overall["published_at"]),
            rolled_back=flags["rolled_back"],
            erasure_fence=(
                None if tombstones is None else ("active" if tombstones else "none")
            ),
            coverage=coverage,
            warnings=self._warnings(flags, overall["freshness"]),
        )
        return out

    @staticmethod
    def _coverage(kinds, generations, now):
        coverage = []
        all_classes: list[str] = []
        retrieved = [g["retrieved_at"] for g in generations if g.get("retrieved_at")]
        published = [g["published_at"] for g in generations if g.get("published_at")]
        flags = {"rolled_back": False, "partial": False, "legacy": False}
        for resource in RESOURCES:
            rows = [g for g in generations if g["resource"] == resource]
            accounts = sum(
                n for kind, n in kinds.items() if kind in SUPPORTED_KINDS[resource]
            )
            states = dict.fromkeys(CACHE_STATES, 0)
            completeness = dict.fromkeys(COMPLETENESS, 0)
            classes = []
            rolled_back = False
            for g in rows:
                done = g.get("completeness") or "not_recorded"
                if done == "complete_empty":
                    done = "complete"  # never show that an account holds nothing
                completeness[done if done in completeness else "not_recorded"] += 1
                cls = freshness.classify(
                    g.get("retrieved_at") or g.get("published_at"), now
                )
                classes.append(cls)
                states["stale" if freshness.is_stale(cls) else "hit"] += 1
                rolled_back = rolled_back or bool(g.get("newer_published"))
            states["miss"] = max(accounts - len(rows), 0)
            flags["rolled_back"] = flags["rolled_back"] or rolled_back
            flags["partial"] = flags["partial"] or completeness["partial"] > 0
            flags["legacy"] = flags["legacy"] or completeness["legacy_unverified"] > 0
            all_classes.extend(classes)
            coverage.append(
                {
                    "resource": resource,
                    "accounts": _bucket(accounts),
                    "cache_states": {k: _bucket(v) for k, v in states.items()},
                    "completeness": {k: _bucket(v) for k, v in completeness.items()},
                    "freshness": _worst(classes),
                    "rolled_back": rolled_back,
                }
            )
        overall = {
            "freshness": _worst(all_classes),
            "retrieved_at": max(retrieved, default=None),
            "published_at": max(published, default=None),
        }
        return coverage, overall, flags

    @staticmethod
    def _warnings(flags, overall_class) -> list[dict[str, str]]:
        codes = [
            code
            for code, flag in (
                ("rolled_back", "rolled_back"),
                ("incomplete_generation", "partial"),
                ("legacy_unverified", "legacy"),
            )
            if flags[flag]
        ]
        codes.extend(
            w["code"]
            for w in freshness.stale_warnings(overall_class, subject=_STALE_SUBJECT)
        )
        return [{"code": code, "message": _WARNINGS[code]} for code in codes]


def read_status(
    *,
    env: Mapping[str, str] | None = None,
    connect: Callable[[], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Read the summary through ``PDP_PORTFOLIO_DB_*`` (fails closed)."""
    env = os.environ if env is None else env
    try:
        settings = ReaderSettings.from_env(env)
    except ReaderConfigError:
        return empty_status(NOT_CONFIGURED)
    owner_id = (env.get(OWNER_ENV) or "").strip()
    if not _UUID.fullmatch(owner_id):
        return empty_status(NOT_CONFIGURED)
    repo = PortfolioReadRepository(
        connect or settings.connect,
        settings.database,
        session_factory=StatusSession,
    )
    return StatusService(repo, clock=clock).status(owner_id)


__all__ = [
    "BLOCKED_REASONS",
    "COUNT_BUCKETS",
    "OWNER_ENV",
    "STATUS_FIELDS",
    "STATUS_QUERIES",
    "StatusService",
    "StatusSession",
    "WARNING_CODES",
    "WARNING_MESSAGES",
    "empty_status",
    "read_status",
]
