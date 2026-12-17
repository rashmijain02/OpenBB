"""Shadow sync orchestration into the SnapTrade source mirror (FS-024, #1565).

One :class:`ShadowSync` run takes a queued FS-017 job (:class:`JobRequest`),
reads the approved resources of the owner-mapped accounts through the FS-008
read stack and writes what it fetched into ``openbb_snaptrade_cache`` through
the FS-013 :class:`MirrorRepository`. It is a *shadow* sync: it never
publishes to the canonical ``openbb_portfolio`` database, never reconciles
and never touches canonical approvals (PRD 13.7: a source generation may
complete while canonical publication awaits review).

Rules
-----
* **Cost guard always.** Reads go only through the reader that
  :func:`~portfolio_utils.snaptrade.retry.build_reader` builds; a reader
  without the $0 :class:`~portfolio_utils.snaptrade.cost_guard.CostGuard`
  is refused at construction.
* **Consent, kill switch and policy epoch.** The FS-017 gate is re-read
  before the run, before every resource, between every transaction page and
  as the last step inside every mirror write transaction before COMMIT
  (PRD 15.2); a change there rolls the write back.
  A paused binding, a revoked/expired consent, a changed binding or consent,
  a resource no longer approved or any policy-epoch change stops the run.
  Pages fetched for the interrupted resource are discarded (never written),
  so a stop never leaves a partial committed batch; resources written before
  the stop are complete atomic batches. The run is closed ``paused`` or
  ``cancelled`` with the reason code.
* **Scope.** Only accounts the owner included through FS-016 mapping
  (open ``included`` links for this binding) are read, and only the
  resources the consent approves. With discovery approved, an included
  account must also be present in the provider's account list; a missing
  one is recorded ``unverified`` (never zero/closed, FR-032).
* **Single flight per binding.** An in-process lock plus the mirror's
  locking claim (:meth:`MirrorRepository.claim_sync_run`). A crashed worker's
  run is taken over after its heartbeat goes stale.
* **Persist before fetch.** The run heartbeat is written before every
  fetch; if MySQL is unavailable nothing more is fetched (PRD 13.7).
* **Completeness.** Incomplete pagination is stored as ``incomplete``
  evidence and never marked complete; the transaction complete-through
  watermark advances only for a complete page set of an account whose
  provider initial sync is known to be done. A run is ``complete`` only when
  every coverage record of it is complete.
* **Clocks.** Request time (``retrieved_at``/``recorded_at``), provider
  ``data_freshness.as_of`` (``source_as_of``) and complete-through are kept
  separately; the provider sends no brokerage effective date for these
  reads, so it stays unknown. Unknown is never filled in.
* **No change.** A complete snapshot whose provider ``as_of`` is not newer
  than the newest complete batch's is recorded as a no-change receipt
  pointing at that batch; no new generation is written.
* **Windows and watchdog (FS-036).** The scheduler may pass an activity
  ``window`` (inclusive dates); the complete-through watermark is set only
  for a window ending at the trailing edge (yesterday), so an older full
  reconcile chunk never moves it. A ``watchdog`` is asked before every fetch
  and told of progress after every successful heartbeat; a no-progress stop
  closes the run ``failed``/``stuck`` and keeps every committed batch.
* Logs carry counts and codes only: no account ids, values or secrets.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Protocol

from ..portfolio_db.connector_control import ConnectorControl, JobRequest
from ..snaptrade_cache.repository import (
    CommitVetoed,
    FetchCompleteness,
    MirrorError,
    MirrorRepository,
    Page,
    StorageThresholdExceeded,
    SyncRunInFlight,
    to_utc,
)
from ..snaptrade_normalize import NormalizationError, normalize_accounts
from .cost_guard import CostGuard
from .envelope import ReadEnvelope, connection_disabled
from .errors import OperationDenied, SnapTradeAdapterError
from .pagination import fetch_snapshot, fetch_transactions
from .ratelimit import RateLimitState
from .retry import ReadAttempt, ResilientReader

logger = logging.getLogger("portfolio_utils.snaptrade.sync")

__all__ = [
    "ADAPTER_VERSION",
    "AccountScope",
    "MappingEngineScope",
    "ResourceOutcome",
    "ShadowSync",
    "SyncConfig",
    "SyncReport",
    "Watchdog",
]

ADAPTER_VERSION = "fs-024/1"
PROVIDER = "snaptrade"
#: ``remote_account_id`` of binding-wide discovery coverage rows.
BINDING_SCOPE = "*"
_SNAPSHOTS = (
    ("positions", "get_positions", "positions_all"),
    ("balances", "get_balances", "balances_v2"),
)
_STOP_STATE = MappingProxyType(
    {
        "paused": "paused",
        "storage_threshold": "paused",
        "mirror_unavailable": "failed",
        "stuck": "failed",
    }
)


class Watchdog(Protocol):
    """No-progress detector (see :class:`.schedule.Watchdog`)."""

    def progress(self) -> None:
        """Record progress."""

    def stop_reason(self) -> str | None:
        """Return a reason code when the run must stop."""


class AccountScope(Protocol):
    """Which remote accounts the owner included for one binding."""

    def included_remote_accounts(
        self, owner_id: str, binding_id: str
    ) -> frozenset[str]:
        """Return remote account ids with an open ``included`` link."""


class MappingEngineScope:  # pylint: disable=too-few-public-methods
    """:class:`AccountScope` over an FS-016 ``MappingEngine`` (duck-typed)."""

    def __init__(self, engine: Any) -> None:
        """Wrap an engine exposing ``links(owner_id)``."""
        self._engine = engine

    def included_remote_accounts(
        self, owner_id: str, binding_id: str
    ) -> frozenset[str]:
        """Return remote ids with an open ``included`` link under ``binding_id``."""
        return frozenset(
            lk.remote_account_id
            for lk in self._engine.links(owner_id)
            if lk.binding_id == binding_id
            and lk.link_state == "included"
            and lk.effective_to is None
            and lk.account_id is not None
        )


@dataclass(frozen=True)
class SyncConfig:
    """Bounds for one run (all validated)."""

    page_size: int = 100
    max_pages: int = 100
    lookback_days: int = 365
    stale_after_seconds: int = 900
    schema_version: str = "snaptrade-openapi-pinned"

    def __post_init__(self) -> None:
        """Validate the bounds."""
        for name, low, high in (
            ("page_size", 1, 1000),
            ("max_pages", 1, 1000),
            ("lookback_days", 1, 3660),
            ("stale_after_seconds", 60, 86400),
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be an integer")
            if not low <= value <= high:
                raise ValueError(f"{name} is out of range")


@dataclass(frozen=True)
class ResourceOutcome:  # pylint: disable=too-many-instance-attributes
    """What one account/resource read produced (restricted: worker use only)."""

    resource: str
    remote_account_id: str = field(repr=False)
    state: str  # coverage state, or "no_change"
    requested_at: datetime
    provider_as_of: datetime | None = None
    effective_date: date | None = None  # never sent by these reads: unknown
    complete_through: date | None = None
    pages: int = 0
    batch_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class SyncReport:
    """Outcome of one run: ids, codes and counts only."""

    job_id: str
    run_id: str | None
    outcome: str  # complete|incomplete|paused|cancelled|blocked|in_flight|failed
    reason: str | None
    counters: Mapping[str, int]
    resources: tuple[ResourceOutcome, ...] = ()


class _Stop(Exception):
    """Internal: the control plane or the mirror says stop (reason code)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _BindingLocks:
    """Non-blocking per-binding locks shared by every instance in a process."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._held: set[str] = set()

    def acquire(self, binding_id: str) -> bool:
        with self._guard:
            if binding_id in self._held:
                return False
            self._held.add(binding_id)
            return True

    def release(self, binding_id: str) -> None:
        with self._guard:
            self._held.discard(binding_id)


_LOCKS = _BindingLocks()


class _PageCapture:
    """Reader wrapper: records every page and runs a check between pages."""

    def __init__(
        self, reader: ResilientReader, between: Callable[[], None] | None = None
    ) -> None:
        self._reader = reader
        self._between = between
        self.pages: list[tuple[str, dict[str, Any], Any]] = []

    @property
    def rate_limit(self) -> RateLimitState:
        return self._reader.rate_limit

    def now(self) -> float:
        return self._reader.now()

    def read(
        self,
        op_id: str,
        path_params: Mapping[str, str] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> ReadAttempt:
        if self.pages and self._between is not None:
            self._between()
        attempt = self._reader.read(op_id, path_params, query)
        self.pages.append((op_id, dict(query or {}), attempt.result.data))
        return attempt

    def as_pages(self) -> list[Page]:
        return [
            Page(body=data, operation=op, request_params=query)
            for op, query, data in self.pages
        ]


def _require_cost_guard(reader: Any) -> None:
    if not isinstance(reader, ResilientReader):
        raise TypeError("shadow sync reads only through build_reader()")
    client = getattr(reader, "_client", None)
    guards = getattr(client, "_guards", ())
    if not any(isinstance(g, CostGuard) for g in guards):
        raise TypeError("the reader has no $0 cost guard; use build_reader()")


def _db_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def _initial_sync_state(flag: bool | None) -> str:
    if flag is True:
        return "done"
    if flag is False:
        return "in_progress"
    return "unknown"


def _reason_of(envelope: ReadEnvelope) -> str:
    if envelope.reasons:
        return envelope.reasons[0].value
    return envelope.error_category or "incomplete"


class _Run:  # pylint: disable=too-few-public-methods
    """Mutable bookkeeping for one run."""

    def __init__(
        self,
        job: JobRequest,
        run_id: str,
        window: tuple[date, date] | None = None,
        watchdog: Watchdog | None = None,
    ) -> None:
        self.job = job
        self.run_id = run_id
        self.window = window
        self.watchdog = watchdog
        self.counters: dict[str, int] = {
            "accounts_in_scope": 0,
            "accounts_unmapped": 0,
            "accounts_missing": 0,
            "resources_complete": 0,
            "resources_incomplete": 0,
            "no_change": 0,
            "connection_disabled": 0,
            "pages": 0,
        }
        self.outcomes: list[ResourceOutcome] = []

    def add(self, outcome: ResourceOutcome) -> None:
        self.outcomes.append(outcome)
        self.counters["pages"] += outcome.pages
        done = outcome.state in ("complete", "verified_empty", "no_change")
        self.counters["resources_complete" if done else "resources_incomplete"] += 1
        if outcome.state == "no_change":
            self.counters["no_change"] += 1
        if outcome.reason == "connection_disabled":
            self.counters["connection_disabled"] += 1


class ShadowSync:
    """Run queued sync jobs into the source mirror (never canonical)."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        reader: ResilientReader,
        mirror: MirrorRepository,
        control: ConnectorControl,
        scope: AccountScope,
        *,
        config: SyncConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        locks: _BindingLocks | None = None,
    ) -> None:
        """Wire the cost-guarded reader, the mirror and the control plane."""
        _require_cost_guard(reader)
        if not isinstance(mirror, MirrorRepository):
            raise TypeError("a MirrorRepository is required")
        self._reader = reader
        self._mirror = mirror
        self._control = control
        self._scope = scope
        self._config = config or SyncConfig()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._locks = locks or _LOCKS

    # -- control -------------------------------------------------------------

    def _stop_reason(self, job: JobRequest) -> str | None:
        gate = self._control.gate(job.owner_id, job.provider)
        if not gate.allowed or gate.binding is None or gate.consent is None:
            return gate.reason or "blocked"
        if gate.binding.id != job.binding_id:
            return "binding_changed"
        if gate.consent.id != job.consent_policy_id:
            return "consent_changed"
        if int(gate.epoch) != int(job.policy_epoch):
            return "stale_epoch"
        if not set(job.resources) <= set(gate.consent.approved_resources):
            return "resource_not_approved"
        return None

    def _commit_check(self, run: _Run) -> Callable[[], str | None]:
        """Re-check kill switch and epoch as the last step before each COMMIT.

        The control store is a different database, so this runs inside the
        mirror write transaction just before COMMIT; a stop rolls the write
        back. Every batch's run row records the epoch it was fetched under.
        """
        return lambda: self._stop_reason(run.job)

    def _check(self, run: _Run) -> None:
        """Watchdog, kill switch + epoch, then the heartbeat (MySQL writable)."""
        if run.watchdog is not None:
            stuck = run.watchdog.stop_reason()
            if stuck is not None:
                raise _Stop(stuck)
        reason = self._stop_reason(run.job)
        if reason is not None:
            raise _Stop(reason)
        try:
            self._mirror.heartbeat(run.run_id)
        except MirrorError as exc:
            raise _Stop(
                "run_state" if exc.error_class == "run_state" else "mirror_unavailable"
            ) from None
        if run.watchdog is not None:
            run.watchdog.progress()

    # -- entry point ---------------------------------------------------------

    def run(
        self,
        job: JobRequest,
        *,
        window: tuple[date, date] | None = None,
        watchdog: Watchdog | None = None,
    ) -> SyncReport:
        """Execute one job; returns a report with codes and counts only.

        ``window`` (inclusive start/end dates) replaces the default trailing
        ``lookback_days`` transaction window; ``watchdog`` stops a run that
        makes no progress (FS-036).
        """
        if job.provider != PROVIDER:
            raise ValueError("unsupported provider")
        if window is not None:
            start, end = window
            if not isinstance(start, date) or not isinstance(end, date):
                raise ValueError("window must be two dates")
            if start > end:
                raise ValueError("window start is after its end")
        if not self._locks.acquire(job.binding_id):
            logger.info("shadow sync skipped: in_flight")
            return SyncReport(job.job_id, None, "in_flight", "in_flight", {})
        try:
            return self._run(job, window, watchdog)
        finally:
            self._locks.release(job.binding_id)

    def _claim(self, job: JobRequest) -> str | SyncReport:
        """Gate, then claim the binding; a report means: do not fetch."""
        reason = self._stop_reason(job)
        if reason is not None:
            logger.info("shadow sync blocked: %s", reason)
            return SyncReport(job.job_id, None, "blocked", reason, {})
        outcome, reason = "failed", "mirror_unavailable"
        try:
            return self._mirror.claim_sync_run(
                binding_id=job.binding_id,
                consent_policy_id=job.consent_policy_id,
                policy_epoch=job.policy_epoch,
                requested_by=job.requested_by,
                scope={"resources": list(job.resources)},
                stale_after_seconds=self._config.stale_after_seconds,
            )
        except SyncRunInFlight:
            outcome = reason = "in_flight"
        except StorageThresholdExceeded:
            outcome, reason = "paused", "storage_threshold"
        except MirrorError:
            pass
        logger.info("shadow sync not started: %s", reason)
        return SyncReport(job.job_id, None, outcome, reason, {})

    def _run(
        self,
        job: JobRequest,
        window: tuple[date, date] | None = None,
        watchdog: Watchdog | None = None,
    ) -> SyncReport:
        claimed = self._claim(job)
        if isinstance(claimed, SyncReport):
            return claimed
        run = _Run(job, claimed, window, watchdog)
        try:
            self._sync(run)
        except CommitVetoed as veto:
            # The kill switch / epoch moved while this resource was in flight:
            # its write was rolled back before COMMIT.
            state = _STOP_STATE.get(veto.reason, "cancelled")
            return self._close(run, state, veto.reason)
        except _Stop as stop:
            state = _STOP_STATE.get(stop.reason, "cancelled")
            return self._close(run, state, stop.reason)
        except StorageThresholdExceeded:
            # The repository already paused the run.
            return self._report(run, "paused", "storage_threshold")
        except OperationDenied as exc:
            return self._close(run, "failed", exc.category)
        except MirrorError as exc:
            return self._close(run, "failed", exc.error_class or "mirror_error")
        except Exception:
            self._close(run, "failed", "internal_error")
            raise
        try:
            self._mirror.complete_sync_run(run.run_id, counters=run.counters)
        except MirrorError as exc:
            if exc.error_class != "incomplete":
                return self._report(run, "failed", exc.error_class or "mirror_error")
            return self._report(run, "incomplete", "incomplete")
        return self._report(run, "complete", None)

    def _close(self, run: _Run, state: str, reason: str | None) -> SyncReport:
        try:
            self._mirror.close_sync_run(
                run.run_id, state=state, error_class=reason, counters=run.counters
            )
        except MirrorError:
            # MySQL is gone: the run's heartbeat goes stale and the next claim
            # closes it as abandoned. Nothing partial was committed.
            logger.warning("shadow sync could not close the run: mirror_unavailable")
        return self._report(run, state, reason)

    def _report(self, run: _Run, outcome: str, reason: str | None) -> SyncReport:
        counters = MappingProxyType(dict(run.counters))
        logger.info(
            "shadow sync outcome=%s reason=%s accounts=%d complete=%d "
            "incomplete=%d no_change=%d pages=%d",
            outcome,
            reason or "-",
            counters["accounts_in_scope"],
            counters["resources_complete"],
            counters["resources_incomplete"],
            counters["no_change"],
            counters["pages"],
        )
        return SyncReport(
            run.job.job_id, run.run_id, outcome, reason, counters, tuple(run.outcomes)
        )

    # -- the run -------------------------------------------------------------

    def _sync(self, run: _Run) -> None:
        job = run.job
        discovered: dict[str, Any] | None = None
        connections: Any = None
        if "accounts" in job.resources:
            found = self._discover(run)
            if found is None:
                return  # discovery failed: recorded; fail closed, fetch nothing
            connections, discovered = found
        included = self._scope.included_remote_accounts(job.owner_id, job.binding_id)
        if discovered is None:
            targets = sorted(included)
        else:
            targets = sorted(included & discovered.keys())
            run.counters["accounts_unmapped"] = len(discovered.keys() - included)
            for missing in sorted(included - discovered.keys()):
                run.counters["accounts_missing"] += 1
                self._record_only(
                    run, missing, "accounts", "unverified", "account_missing"
                )
        run.counters["accounts_in_scope"] = len(targets)
        if not targets:
            logger.warning("shadow sync: no mapped and approved account in scope")
        for remote_id in targets:
            account = discovered.get(remote_id) if discovered else None
            disabled = None
            if (
                account is not None
                and connections is not None
                and account.connection_id
            ):
                disabled = connection_disabled(connections, account.connection_id)
            for resource, op_id, mirror_resource in _SNAPSHOTS:
                if resource in job.resources:
                    self._snapshot(
                        run, remote_id, op_id, mirror_resource, disabled, account
                    )
            if "transactions" in job.resources:
                self._transactions(run, remote_id, disabled, account)

    def _now(self) -> datetime:
        return to_utc(self._clock()) or datetime.now(timezone.utc)

    def _record_only(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        run: _Run,
        remote_id: str,
        resource: str,
        state: str,
        reason: str | None,
        pages: list[Page] | None = None,
        **extra: Any,
    ) -> None:
        requested = self._now()
        self._mirror.record_observation(
            run.run_id,
            binding_id=run.job.binding_id,
            remote_account_id=remote_id,
            resource=resource,
            pages=pages or [],
            state=state,
            schema_version=self._config.schema_version,
            before_commit=self._commit_check(run),
            error_class=reason,
            **extra,
        )
        if remote_id != BINDING_SCOPE:
            run.add(
                ResourceOutcome(
                    resource,
                    remote_id,
                    state,
                    requested,
                    pages=len(pages or []),
                    reason=reason,
                )
            )

    def _discover(self, run: _Run) -> tuple[Any, dict[str, Any]] | None:
        """Read connections and accounts; record both; None when it failed."""
        results: dict[str, Any] = {}
        for resource, op_id in (
            ("connections", "list_connections"),
            ("accounts", "list_accounts"),
        ):
            self._check(run)
            try:
                attempt = self._reader.read(op_id)
            except OperationDenied:
                raise
            except SnapTradeAdapterError as exc:
                code = getattr(exc, "last_category", None) or exc.category
                self._record_only(run, BINDING_SCOPE, resource, "error", code)
                return None
            data = attempt.result.data
            page = [Page(body=data, operation=op_id)]
            run.counters["pages"] += 1
            normalized = None
            if isinstance(data, list) and resource == "accounts":
                try:
                    normalized = normalize_accounts(data)
                except NormalizationError:
                    data = None  # recorded as malformed: fail closed
            if not isinstance(data, list):
                self._record_only(
                    run, BINDING_SCOPE, resource, "error", "malformed_page", page
                )
                return None
            self._record_only(
                run,
                BINDING_SCOPE,
                resource,
                "complete" if data else "verified_empty",
                None,
                page,
            )
            results[resource] = normalized if normalized is not None else data
        accounts = {a.provider_account_id: a for a in results["accounts"].accounts}
        return results["connections"], accounts

    def _snapshot(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        run: _Run,
        remote_id: str,
        op_id: str,
        resource: str,
        disabled: bool | None,
        account: Any,
    ) -> None:
        self._check(run)
        requested = self._now()
        capture = _PageCapture(self._reader)
        envelope = fetch_snapshot(
            capture, op_id, remote_id, connection_is_disabled=disabled
        )
        pages = capture.as_pages()
        as_of = to_utc(envelope.data_as_of)
        initial = _initial_sync_state(
            getattr(account, "holdings_initial_sync_completed", None)
            if resource == "positions_all"
            else None
        )
        if disabled is True:
            self._record_only(
                run, remote_id, resource, "unverified", "connection_disabled", pages
            )
            return
        if not envelope.is_complete and not pages:
            self._record_only(run, remote_id, resource, "error", _reason_of(envelope))
            return
        if envelope.is_complete and as_of is not None:
            prior = self._mirror.latest_complete_batch(
                run.job.binding_id, remote_id, resource
            )
            if prior is not None and prior[1] is not None and as_of <= prior[1]:
                self._mirror.record_observation(
                    run.run_id,
                    binding_id=run.job.binding_id,
                    remote_account_id=remote_id,
                    resource=resource,
                    pages=pages,
                    state="complete",
                    batch_id=prior[0],
                    initial_sync_state=initial,
                    schema_version=self._config.schema_version,
                    before_commit=self._commit_check(run),
                )
                run.add(
                    ResourceOutcome(
                        resource,
                        remote_id,
                        "no_change",
                        requested,
                        provider_as_of=as_of,
                        pages=len(pages),
                        batch_id=prior[0],
                    )
                )
                return
        result = self._mirror.write_batch(
            run.run_id,
            binding_id=run.job.binding_id,
            remote_account_id=remote_id,
            resource=resource,
            pages=pages,
            completeness=FetchCompleteness(
                complete=envelope.is_complete,
                expected_pages=1,
                initial_sync_state=initial,
            ),
            schema_version=self._config.schema_version,
            before_commit=self._commit_check(run),
            adapter_version=ADAPTER_VERSION,
            source_as_of=_db_time(as_of),
        )
        state = {"complete_empty": "verified_empty", "quarantined": "error"}.get(
            result.completion_state, result.completion_state
        )
        reason = (
            None if result.success else (result.error_class or _reason_of(envelope))
        )
        run.add(
            ResourceOutcome(
                resource,
                remote_id,
                state,
                requested,
                provider_as_of=as_of,
                pages=len(pages),
                batch_id=result.batch_id,
                reason=reason,
            )
        )

    def _transactions(
        self, run: _Run, remote_id: str, disabled: bool | None, account: Any
    ) -> None:
        self._check(run)
        requested = self._now()
        trailing_edge = requested.date() - timedelta(days=1)
        if run.window is not None:
            window_start, window_end = run.window
        else:
            window_end = trailing_edge
            window_start = window_end - timedelta(days=self._config.lookback_days - 1)
        capture = _PageCapture(self._reader, between=lambda: self._check(run))
        envelope = fetch_transactions(
            capture,
            remote_id,
            connection_is_disabled=disabled,
            start_date=window_start.isoformat(),
            end_date=window_end.isoformat(),
            page_size=self._config.page_size,
            max_pages=self._config.max_pages,
        )
        pages = capture.as_pages()
        initial_flag = getattr(account, "transactions_initial_sync_completed", None)
        through: date | None = None
        reason: str | None = None
        if disabled is True:
            state, reason = "unverified", "connection_disabled"
        elif envelope.is_complete:
            state = "verified_empty" if not envelope.records else "complete"
            # The watermark needs a complete page set AND a provider history
            # known to be fully loaded; otherwise complete-through stays unknown.
            # An older chunk (full reconcile) never moves the watermark.
            through = (
                window_end
                if initial_flag is True and window_end == trailing_edge
                else None
            )
        else:
            state = "incomplete" if pages else "error"
            reason = _reason_of(envelope)
        self._mirror.record_observation(
            run.run_id,
            binding_id=run.job.binding_id,
            remote_account_id=remote_id,
            resource="transactions",
            pages=pages,
            state=state,
            window_start=window_start.isoformat(),
            window_end=window_end.isoformat(),
            complete_through=through.isoformat() if through else None,
            initial_sync_state=_initial_sync_state(initial_flag),
            error_class=reason,
            schema_version=self._config.schema_version,
            before_commit=self._commit_check(run),
        )
        run.add(
            ResourceOutcome(
                "transactions",
                remote_id,
                state,
                requested,
                complete_through=through,
                pages=len(pages),
                reason=reason,
            )
        )
