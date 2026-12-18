"""Connector control plane: consent, policy epochs, enqueue-only sync (#1558).

FS-017. The import-wizard routes (``import_wizard/connector_routes.py``) call
:class:`ConnectorControl`; the sync worker (FS-024) and publishers (FS-027-029)
read the policy epoch through :func:`read_policy_epoch` /
:func:`epoch_is_current` and refuse work whose epoch is stale (PRD 15.2).

Rules this module enforces:

* No binding, no consent, revoked or expired consent, a row owned by another
  owner, or a paused/disconnected binding: nothing can be enqueued, and the
  blocked reason is readable through :meth:`ConnectorControl.status` (AT-01).
* Every control change (consent approve/revoke, pause, resume, disconnect,
  reconnect, reconnect completion) is one
  :class:`PolicyChange`, committed atomically by the repository, and always
  increments the owner's policy epoch.
* :meth:`ConnectorControl.request_sync` only records a :class:`JobRequest` on a
  :class:`JobQueue`. It never fetches and never returns financial data. The
  gate reads epoch, binding and consent as one :class:`ControlSnapshot`
  (:meth:`ControlRepository.gate_snapshot`: epoch first, atomically with
  respect to :meth:`ControlRepository.commit_change`), and the job carries
  that epoch: the one its consent was verified under. A revoke or pause that
  commits afterwards bumps the epoch, so the worker sees the job as stale.
* Only read-only resources can be approved; orders, lots and anything
  billable (D6/D8) are refused here, before any adapter exists.
* :meth:`ConnectorControl.status` returns the D5 operational allowlist only.

Lifecycle (FS-038 #1579, PRD 15.5 items 1-3, FR-042..FR-044):

* **Pause** stops enqueue (gate) and publication (the publishers' connector
  fence), keeps the binding, its secret reference, the consent and every fact,
  and is undone by :meth:`ConnectorControl.resume`. Pause is only offered
  from ``ready`` / ``consent_required`` (:data:`PAUSABLE_STATES`), so resume
  can never turn a pending-continuity binding (``verifying``,
  ``mapping_required``) into ``ready``; to stop one of those, disconnect.
* **Consent revoke** moves only a ``ready`` binding to ``consent_required``
  (re-approval returns it to ``ready``); any other state is kept, so
  revoke + re-approve cannot skip continuity either.
* **Local disconnect** needs the explicit confirmation word ``disconnect``. In
  one change it revokes the local consent, sets the binding ``disconnected``
  (stamping ``disconnected_at``), replaces the secret reference with a locked
  tombstone (:data:`LOCKED_SECRET_PREFIX` + the old name) and bumps the epoch, so every queued
  or in-flight batch is stale. Nothing is deleted: history stays and is
  labelled disconnected. It never calls SnapTrade: it does not revoke the
  Fidelity authorization and does not erase the SnapTrade workspace
  (:data:`LIFECYCLE_TEXT` says so to the owner).
* **Reconnect** moves a disconnected / reconnect-required / disabled /
  mapping-required binding to ``verifying`` (a disconnected one needs an active
  consent and a secret reference other than the locked one; the worker only
  runs when the binding's reference equals its configured credential
  reference, so the old key file is unusable). Only
  :meth:`ConnectorControl.complete_reconnect` (compare-and-set on the state
  *and* the reconnect's epoch) with a continuous
  :class:`~.connector_continuity.ContinuityResult` returns it to ``ready``;
  any mismatch goes to ``mapping_required`` for owner review. A binding stuck
  in ``verifying`` (a consent change bumped the epoch, so completion conflicts)
  is recovered by calling :meth:`ConnectorControl.reconnect` again: it starts a
  fresh verification under a new epoch.

Channel (#1646): owner lifecycle events carry the :class:`ConnectorControl`'s
``channel`` (``operator_cli`` for the operator CLI, :mod:`.connector_cli`) and an
optional ``reason_sha256`` (SHA-256 of the operator's reason text, never the
text). The import-wizard routes leave both ``None`` (stored as NULL), so they
work before ``migrate_lifecycle_channel`` is applied; NULL therefore means an
owner-session route (``actor = 'owner'``) or the system.

Erasure (FS-039 #1580): :class:`Tombstone` rows record a confirmed local
erasure. :meth:`ConnectorControl.reconnect` refuses a tombstoned binding, so a
restored or re-entered binding never resumes; the worker and publishers refuse
it too (``erasure_ledger``).

Logs carry reason classes and counts, never owner ids, secrets or values.
This module has no network, adapter or database-driver imports.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from . import wire_contract

LOG = logging.getLogger("portfolio_utils.portfolio_db.connector_control")

PROVIDERS = frozenset({"snaptrade"})
# Read-only resources the owner may approve. Orders and lots are deferred (D6),
# recent-orders is billable (D8); trade/transfer never exist here.
APPROVABLE_RESOURCES = frozenset({"accounts", "balances", "positions", "transactions"})
CONSENT_MAX_AGE = timedelta(days=365)
BLOCKING_STATES = frozenset(
    {"paused", "disconnected", "disabled", "reconnect_required"}
)
STATUS_FIELDS = frozenset(
    {
        "provider",
        "read_only_mode",
        "configured",
        "connection_state",
        "blocked",
        "blocked_reason",
        "policy_epoch",
        "queued_jobs",
        "last_successful_retrieval_at",
        "last_publication_at",
    }
)
_VERSION_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")  # fullmatch only (#1726)
_GATE_RE = re.compile(r"[A-Za-z0-9._-]{1,16}")  # fullmatch only (#1726)
# A secret-store *name* (never a value); ``:`` is excluded so no owner-supplied
# name can look like the locked tombstone. Always ``fullmatch``: ``$`` also
# matches before a trailing newline (#1710). ``migrate_connector_binding_creation``
# enforces the same pattern in the database, anchored with ``\z``.
SECRET_REF_PATTERN = r"[A-Za-z0-9._-]{1,64}"  # noqa: S105  # nosec B105 (a name)
_SECRET_REF_RE = re.compile(SECRET_REF_PATTERN)
LOCKED_SECRET_PREFIX = "locked:"  # noqa: S105  # nosec B105 (a name prefix)
DISCONNECT_CONFIRMATION = "disconnect"
PAUSABLE_STATES = frozenset({"ready", "consent_required"})
# Lifecycle-event channels (#1646); ``None`` (NULL) is the wizard route.
CHANNELS = frozenset({"owner_session", "operator_cli"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# ``verifying`` is the #1579 review recovery path: reconnecting again restarts a
# verification whose completion conflicted (the epoch moved underneath it).
RECONNECTABLE_STATES = frozenset(
    {"disconnected", "reconnect_required", "disabled", "mapping_required", "verifying"}
)
# Owner-visible text (FR-044, AT-23): four distinct outcomes, only the first
# two are performed by OpenBB; the others happen in Fidelity / SnapTrade.
LIFECYCLE_TEXT: dict[str, dict[str, Any]] = {
    "pause": {
        "title": "Pause local sync",
        "performed_here": True,
        "effect": (
            "OpenBB stops new SnapTrade calls and stops publishing. Existing "
            "facts, the connection and its consent are kept. Resume at any time."
        ),
    },
    "local_disconnect": {
        "title": "Disconnect OpenBB (local)",
        "performed_here": True,
        "effect": (
            "OpenBB revokes its own local consent, locks the local key "
            "reference and stops all jobs; batches already fetched can no "
            "longer publish. History is kept and labelled disconnected. This "
            "does not revoke Fidelity access and does not delete any data held "
            "by SnapTrade."
        ),
    },
    "upstream_revoke": {
        "title": "Revoke the Fidelity authorization (upstream)",
        "performed_here": False,
        "effect": (
            "Done by the owner in the official SnapTrade or Fidelity controls. "
            "OpenBB cannot do this and never claims it was done."
        ),
    },
    "vendor_erase": {
        "title": "Erase SnapTrade workspace data (vendor)",
        "performed_here": False,
        "effect": (
            "Done by the owner through the SnapTrade Personal workspace "
            "deletion process; other apps sharing those connections can lose "
            "access. OpenBB never requests it."
        ),
    },
}


class ControlError(ValueError):
    """A refused control request; ``kind`` is ``invalid`` or ``conflict``."""

    def __init__(self, message: str, kind: str = "invalid") -> None:
        super().__init__(message)
        self.kind = kind


class SyncBlocked(ControlError):
    """A sync request refused by the consent/policy gate."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"sync blocked: {reason}", kind="conflict")
        self.reason = reason


@dataclass(frozen=True)
class Binding:
    """A connector binding (``connector_bindings``): no secret, only its id."""

    id: str
    owner_id: str
    provider: str
    state: str


@dataclass(frozen=True)
class ConsentRecord:
    """One ``consent_policies`` row."""

    id: str
    owner_id: str
    provider: str
    policy_version: str
    approved_resources: tuple[str, ...]
    approved_at: datetime
    revoked_at: datetime | None = None
    gate_ref: str | None = None
    mode: str = "personal_key_read_only"


@dataclass(frozen=True)
class LifecycleEvent:  # pylint: disable=too-many-instance-attributes
    """One ``connector_lifecycle_events`` row."""

    owner_id: str
    binding_id: str
    event: str
    actor: str
    at: datetime
    outcome_class: str
    # #1646: how the owner acted (``operator_cli``) and the SHA-256 of a reason;
    # ``None`` for the wizard routes and system events (stored as NULL).
    channel: str | None = None
    reason_sha256: str | None = None


@dataclass(frozen=True)
class Tombstone:
    """One ``erasure_tombstones`` row (FS-039): ids and digests only, no values.

    ``secret_ref_sha256`` is the SHA-256 of the binding's secret-store *name*
    (without the ``locked:`` prefix), so a restored binding or worker that names
    the same credential is recognised without storing the name.
    """

    id: str
    owner_id: str
    provider: str
    binding_id: str
    secret_ref_sha256: str
    preview_sha256: str
    erased_at: datetime


@dataclass(frozen=True)
class LedgerAnchor:
    """One ``erasure_ledger_anchors`` row (#1637): the owner's last anchored
    position in the erasure ledger (entry count and the chain hash there).
    """

    entry_count: int
    tail_sha256: str


@dataclass(frozen=True)
class PolicyChange:
    """One atomic control change; committing it always bumps the epoch."""

    owner_id: str
    provider: str
    reason_class: str
    at: datetime
    new_consent: ConsentRecord | None = None
    revoke_active_consent: bool = False
    binding_id: str | None = None
    binding_state: str | None = None
    lifecycle: LifecycleEvent | None = None
    # Replace the binding's secret-store name (a locked tombstone on disconnect).
    binding_secret_ref: str | None = None
    # True stamps ``disconnected_at`` with ``at``; None leaves it unchanged.
    binding_disconnected: bool | None = None
    # Compare-and-set: the change applies only if the binding is still in this
    # state at commit time; otherwise the repository raises a conflict.
    binding_expected_state: str | None = None
    # Compare-and-set on the owner's epoch: applies only if it is still this.
    expected_epoch: int | None = None


@dataclass(frozen=True)
class JobRequest:
    """An enqueued sync request (``source_sync_runs`` row in state queued)."""

    job_id: str
    owner_id: str
    binding_id: str
    provider: str
    consent_policy_id: str
    policy_epoch: int
    requested_by: str
    resources: tuple[str, ...]
    queued_at: datetime
    state: str = "queued"


@dataclass(frozen=True)
class JobStatus:
    """Operational status of one job (no financial data)."""

    job_id: str
    state: str
    queued_at: datetime
    error_class: str | None = None


@dataclass(frozen=True)
class ControlSnapshot:
    """Epoch, binding and active consent read atomically (no change between)."""

    epoch: int
    binding: Binding | None
    consent: ConsentRecord | None


@dataclass(frozen=True)
class GateResult:
    """Outcome of the consent/policy gate."""

    allowed: bool
    reason: str | None
    binding: Binding | None = None
    consent: ConsentRecord | None = None
    epoch: int = 0


class ControlRepository(Protocol):
    """Narrow persistence for consent, bindings and policy epochs."""

    def binding(self, owner_id: str, provider: str) -> Binding | None:
        """Return the owner's binding for ``provider`` or ``None``."""

    def active_consent(self, owner_id: str, provider: str) -> ConsentRecord | None:
        """Return the newest unrevoked consent for owner and provider."""

    def consent_version_exists(
        self, owner_id: str, provider: str, policy_version: str
    ) -> bool:
        """Return whether this policy version was ever recorded."""

    def current_epoch(self, owner_id: str) -> int:
        """Return the owner's current policy epoch (0 when none)."""

    def commit_change(self, change: PolicyChange) -> int:
        """Apply ``change`` atomically, bump and return the new epoch."""

    def gate_snapshot(self, owner_id: str, provider: str) -> ControlSnapshot:
        """Read epoch (first), binding and active consent with no change between."""

    def binding_secret_ref(self, owner_id: str, binding_id: str) -> str | None:
        """Return the binding's secret-store name (never a secret value)."""

    def tombstones(self, owner_id: str, provider: str) -> tuple[Tombstone, ...]:
        """Return the owner's erasure tombstones for ``provider`` (FS-039)."""

    def ledger_anchor(self, owner_id: str) -> LedgerAnchor | None:
        """Return the owner's erasure-ledger anchor, ``None`` if none yet (#1637)."""


class JobQueue(Protocol):
    """Enqueue-only job sink; the worker (FS-024) consumes it."""

    def enqueue(self, request: JobRequest) -> None:
        """Record ``request``; must not fetch anything."""

    def get(self, owner_id: str, job_id: str) -> JobStatus | None:
        """Return the owner's job status or ``None``."""

    def count_queued(self, owner_id: str, provider: str) -> int:
        """Return the number of queued jobs."""

    def last_success(
        self, owner_id: str, provider: str
    ) -> tuple[datetime | None, datetime | None]:
        """Return (last successful retrieval, last publication) times."""


def read_policy_epoch(repo: ControlRepository, owner_id: str) -> int:
    """Return the owner's current policy epoch (worker/publisher API)."""
    return int(repo.current_epoch(owner_id))


def epoch_is_current(repo: ControlRepository, owner_id: str, epoch: int) -> bool:
    """Return whether ``epoch`` still equals the owner's current epoch."""
    return read_policy_epoch(repo, owner_id) == int(epoch)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    # #1695: RFC 3339 UTC with ``Z``, like the read API (was ``+00:00``).
    return wire_contract.instant(_utc(value)) if value else None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def check_resources(resources: Iterable[str]) -> tuple[str, ...]:
    """Return the resources as a sorted tuple or raise :class:`ControlError`."""
    items = tuple(resources)
    if not items or not all(isinstance(r, str) for r in items):
        raise ControlError("choose at least one resource")
    if len(set(items)) != len(items):
        raise ControlError("resources must be unique")
    bad = set(items) - APPROVABLE_RESOURCES
    if bad:
        raise ControlError(
            "unsupported resource; allowed: " + ", ".join(sorted(APPROVABLE_RESOURCES))
        )
    return tuple(sorted(items))


def _check_provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ControlError("unsupported provider")
    return provider


class ConnectorControl:
    """Consent gate, epoch-bumping control changes and enqueue-only sync."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        repo: ControlRepository,
        queue: JobQueue,
        clock: Callable[[], datetime] = _now,
        consent_max_age: timedelta = CONSENT_MAX_AGE,
        *,
        channel: str | None = None,
        reason_sha256: str | None = None,
    ) -> None:
        """``channel`` and ``reason_sha256`` stamp the owner lifecycle events (#1646)."""
        if channel is not None and channel not in CHANNELS:
            raise ControlError("invalid channel")
        if reason_sha256 is not None and not _SHA256_RE.match(reason_sha256):
            raise ControlError("invalid reason digest")
        self.repo = repo
        self.queue = queue
        self.clock = clock
        self.consent_max_age = consent_max_age
        self.channel = channel
        self.reason_sha256 = reason_sha256

    # -- gate ----------------------------------------------------------------
    def gate(self, owner_id: str, provider: str) -> GateResult:
        """Return whether a sync for owner and provider may be enqueued now."""
        if provider not in PROVIDERS:
            return GateResult(False, "unsupported_provider")
        snap = self.repo.gate_snapshot(owner_id, provider)
        epoch, binding = int(snap.epoch), snap.binding
        if binding is None:
            return GateResult(False, "unconfigured", epoch=epoch)
        if binding.owner_id != owner_id or binding.provider != provider:
            return GateResult(False, "wrong_owner", epoch=epoch)
        if binding.state in BLOCKING_STATES:
            return GateResult(False, binding.state, binding, epoch=epoch)
        consent = snap.consent
        if consent is None or consent.revoked_at is not None:
            return GateResult(False, "consent_required", binding, epoch=epoch)
        if consent.owner_id != owner_id or consent.provider != provider:
            return GateResult(False, "wrong_owner", binding, epoch=epoch)
        now = _utc(self.clock())
        approved = _utc(consent.approved_at)
        if approved > now:
            return GateResult(False, "consent_invalid", binding, epoch=epoch)
        if now - approved > self.consent_max_age:
            return GateResult(False, "consent_expired", binding, epoch=epoch)
        return GateResult(True, None, binding, consent, epoch)

    # -- enqueue only --------------------------------------------------------
    def request_sync(
        self,
        owner_id: str,
        provider: str,
        resources: Iterable[str],
        requested_by: str = "owner",
    ) -> JobRequest:
        """Record a queued job request; never fetches, never returns data."""
        wanted = check_resources(resources)
        if requested_by not in ("owner", "schedule"):
            raise ControlError("invalid requester")
        gate = self.gate(owner_id, provider)
        if not gate.allowed or gate.binding is None or gate.consent is None:
            LOG.info("sync request blocked: %s", gate.reason)
            raise SyncBlocked(gate.reason or "blocked")
        if not set(wanted) <= set(gate.consent.approved_resources):
            LOG.info("sync request blocked: resource_not_approved")
            raise SyncBlocked("resource_not_approved")
        request = JobRequest(
            job_id=str(uuid.uuid4()),
            owner_id=owner_id,
            binding_id=gate.binding.id,
            provider=provider,
            consent_policy_id=gate.consent.id,
            # The epoch the consent was verified under, never a later read.
            policy_epoch=gate.epoch,
            requested_by=requested_by,
            resources=wanted,
            queued_at=_utc(self.clock()),
        )
        self.queue.enqueue(request)
        LOG.info("sync request queued: %d resources", len(wanted))
        return request

    # -- control changes (each bumps the epoch) ------------------------------
    def approve_consent(
        self,
        owner_id: str,
        provider: str,
        policy_version: str,
        resources: Iterable[str],
        gate_ref: str | None = None,
    ) -> int:
        """Record a new consent version (replacing the active one)."""
        _check_provider(provider)
        approved = check_resources(resources)
        if not isinstance(policy_version, str) or not _VERSION_RE.fullmatch(
            policy_version
        ):
            raise ControlError("invalid policy version")
        if gate_ref is not None and not _GATE_RE.fullmatch(gate_ref):
            raise ControlError("invalid gate reference")
        if self.repo.consent_version_exists(owner_id, provider, policy_version):
            raise ControlError("policy version already recorded", kind="conflict")
        now = _utc(self.clock())
        binding = self.repo.binding(owner_id, provider)
        record = ConsentRecord(
            id=str(uuid.uuid4()),
            owner_id=owner_id,
            provider=provider,
            policy_version=policy_version,
            approved_resources=approved,
            approved_at=now,
            gate_ref=gate_ref,
        )
        state = None
        if binding is not None and binding.state == "consent_required":
            state = "ready"
        return self._commit(
            PolicyChange(
                owner_id=owner_id,
                provider=provider,
                reason_class="consent_approved",
                at=now,
                new_consent=record,
                revoke_active_consent=True,
                binding_id=binding.id if binding and state else None,
                binding_state=state,
            )
        )

    def revoke_consent(self, owner_id: str, provider: str) -> int:
        """Revoke the active consent."""
        _check_provider(provider)
        if self.repo.active_consent(owner_id, provider) is None:
            raise ControlError("no active consent", kind="conflict")
        now = _utc(self.clock())
        binding = self.repo.binding(owner_id, provider)
        state, event = None, None
        if binding is not None:
            event = self._owner_event(owner_id, binding.id, "revoke", now, "ok")
            if binding.state == "ready":
                state = "consent_required"
        return self._commit(
            PolicyChange(
                owner_id=owner_id,
                provider=provider,
                reason_class="consent_revoked",
                at=now,
                revoke_active_consent=True,
                binding_id=binding.id if binding else None,
                binding_state=state,
                lifecycle=event,
            )
        )

    def pause(self, owner_id: str, provider: str) -> int:
        """Pause the binding: blocks enqueue and stales in-flight epochs."""
        binding = self._owned_binding(owner_id, provider)
        if binding.state not in PAUSABLE_STATES:
            raise ControlError(f"connector is {binding.state}", kind="conflict")
        return self._lifecycle(binding, "pause", "paused", "paused")

    def resume(self, owner_id: str, provider: str) -> int:
        """Resume a paused binding (consent is checked again by the gate)."""
        binding = self._owned_binding(owner_id, provider)
        if binding.state != "paused":
            raise ControlError("connector is not paused", kind="conflict")
        consent = self.repo.active_consent(owner_id, provider)
        state = "ready" if consent is not None else "consent_required"
        return self._lifecycle(binding, "resume", state, "resumed")

    def disconnect(self, owner_id: str, provider: str, confirm: str | None) -> int:
        """Local disconnect: revoke local use, lock the secret ref, bump epoch.

        Local only: no SnapTrade or broker call exists on this path.
        """
        if confirm != DISCONNECT_CONFIRMATION:
            raise ControlError("disconnect needs its explicit confirmation")
        binding = self._owned_binding(owner_id, provider)
        if binding.state == "disconnected":
            raise ControlError("connector is disconnected", kind="conflict")
        old = self.repo.binding_secret_ref(owner_id, binding.id) or binding.id
        now = _utc(self.clock())
        return self._commit(
            PolicyChange(
                owner_id=owner_id,
                provider=provider,
                reason_class="disconnected",
                at=now,
                revoke_active_consent=True,
                binding_id=binding.id,
                binding_state="disconnected",
                binding_secret_ref=f"{LOCKED_SECRET_PREFIX}{old[:64]}",
                binding_disconnected=True,
                lifecycle=self._owner_event(
                    owner_id, binding.id, "disconnect", now, "local_disconnect"
                ),
            )
        )

    def reconnect(
        self, owner_id: str, provider: str, secret_ref: str | None = None
    ) -> int:
        """Move a reconnectable binding to ``verifying`` (continuity pending)."""
        binding = self._owned_binding(owner_id, provider)
        if any(
            t.binding_id == binding.id for t in self.repo.tombstones(owner_id, provider)
        ):
            # FS-039: an erased binding never comes back (restored or not).
            raise ControlError("connector was erased", kind="conflict")
        if binding.state not in RECONNECTABLE_STATES:
            raise ControlError(f"connector is {binding.state}", kind="conflict")
        if secret_ref is not None and (
            not isinstance(secret_ref, str) or not _SECRET_REF_RE.fullmatch(secret_ref)
        ):
            raise ControlError("invalid secret reference")
        current = self.repo.binding_secret_ref(owner_id, binding.id) or ""
        # casefold: the DB trigger (#1630) compares in the column's ci collation
        locked = current[len(LOCKED_SECRET_PREFIX) :].casefold()
        if current.startswith(LOCKED_SECRET_PREFIX) and (
            secret_ref is None or secret_ref.casefold() == locked
        ):
            raise ControlError("a new secret reference is required")
        if self.repo.active_consent(owner_id, provider) is None:
            raise ControlError("consent_required", kind="conflict")
        now = _utc(self.clock())
        return self._commit(
            PolicyChange(
                owner_id=owner_id,
                provider=provider,
                reason_class="reconnect_verifying",
                at=now,
                binding_id=binding.id,
                binding_state="verifying",
                binding_secret_ref=secret_ref,
                lifecycle=self._owner_event(
                    owner_id, binding.id, "reconnect", now, "verifying"
                ),
            )
        )

    def complete_reconnect(  # pylint: disable=too-many-arguments
        self,
        owner_id: str,
        provider: str,
        binding_id: str,
        result: Any,
        reconnect_epoch: int,
    ) -> int:
        """Finish a reconnect: ``ready`` only when continuity holds.

        ``result`` is a :class:`~.connector_continuity.ContinuityResult` for the
        reconnect that returned ``reconnect_epoch``. The change commits only if
        the binding is still ``verifying`` and the epoch is still that one, so a
        stale result never completes a newer reconnect or overrides a pause.
        Any mismatch goes to ``mapping_required`` (owner review); nothing merges.
        """
        binding = self._owned_binding(owner_id, provider)
        if binding.id != binding_id or binding.state != "verifying":
            raise ControlError("connector is not verifying", kind="conflict")
        ok = bool(getattr(result, "continuous", False))
        state = "ready" if ok else "mapping_required"
        outcome = "continuity_ok" if ok else "continuity_review"
        now = _utc(self.clock())
        return self._commit(
            PolicyChange(
                owner_id=owner_id,
                provider=provider,
                reason_class=outcome,
                at=now,
                binding_id=binding.id,
                binding_state=state,
                binding_expected_state="verifying",
                expected_epoch=int(reconnect_epoch),
                lifecycle=LifecycleEvent(
                    owner_id, binding.id, "reconnect", "system", now, outcome
                ),
            )
        )

    def current_epoch(self, owner_id: str) -> int:
        """Return the owner's current policy epoch."""
        return read_policy_epoch(self.repo, owner_id)

    def require_binding(self, owner_id: str, provider: str) -> None:
        """Raise :class:`ControlError` unless the owner has this connector."""
        self._owned_binding(owner_id, provider)

    def record_mapping_change(self, owner_id: str, provider: str) -> int:
        """Bump the policy epoch after an owner account-mapping decision (#1566).

        A batch fetched or approved under the previous mapping carries the old
        epoch, so the snapshot publisher (#1569) refuses it
        (``policy_epoch_changed``). No binding or consent state changes.
        """
        binding = self._owned_binding(owner_id, provider)
        return self._commit(
            PolicyChange(
                owner_id=binding.owner_id,
                provider=binding.provider,
                reason_class="mapping_decision",
                at=_utc(self.clock()),
            )
        )

    # -- status (D5 allowlist) ----------------------------------------------
    def status(self, owner_id: str, provider: str) -> dict[str, Any]:
        """Return operational status only (PRD 15.3 item 5 allowlist)."""
        _check_provider(provider)
        gate = self.gate(owner_id, provider)
        binding = self.repo.binding(owner_id, provider)
        owned = binding is not None and binding.owner_id == owner_id
        retrieved, published = self.queue.last_success(owner_id, provider)
        return {
            "provider": provider,
            "read_only_mode": True,
            "configured": owned,
            "connection_state": binding.state if owned and binding else "unconfigured",
            "blocked": not gate.allowed,
            "blocked_reason": gate.reason,
            "policy_epoch": gate.epoch,
            "queued_jobs": int(self.queue.count_queued(owner_id, provider)),
            "last_successful_retrieval_at": _iso(retrieved),
            "last_publication_at": _iso(published),
        }

    def job_status(self, owner_id: str, job_id: str) -> dict[str, Any] | None:
        """Return one job's operational status or ``None``."""
        job = self.queue.get(owner_id, job_id)
        if job is None:
            return None
        return {
            "job_id": job.job_id,
            "state": job.state,
            "queued_at": _iso(job.queued_at),
            "error_class": job.error_class,
        }

    # -- helpers ---------------------------------------------------------------
    def _owned_binding(self, owner_id: str, provider: str) -> Binding:
        _check_provider(provider)
        binding = self.repo.binding(owner_id, provider)
        if binding is None or binding.owner_id != owner_id:
            raise ControlError("connector is not configured", kind="conflict")
        return binding

    def _lifecycle(self, binding: Binding, event: str, state: str, reason: str) -> int:
        now = _utc(self.clock())
        return self._commit(
            PolicyChange(
                owner_id=binding.owner_id,
                provider=binding.provider,
                reason_class=reason,
                at=now,
                binding_id=binding.id,
                binding_state=state,
                lifecycle=self._owner_event(
                    binding.owner_id, binding.id, event, now, "ok"
                ),
            )
        )

    def _owner_event(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, owner_id: str, binding_id: str, event: str, at: datetime, outcome: str
    ) -> LifecycleEvent:
        return LifecycleEvent(
            owner_id,
            binding_id,
            event,
            "owner",
            at,
            outcome,
            channel=self.channel,
            reason_sha256=self.reason_sha256,
        )

    def _commit(self, change: PolicyChange) -> int:
        epoch = self.repo.commit_change(change)
        LOG.info("policy change %s: epoch %d", change.reason_class, epoch)
        return epoch


@dataclass
class InMemoryControlRepository:
    """Thread-safe in-memory :class:`ControlRepository` (tests, unconfigured)."""

    bindings: dict[tuple[str, str], Binding] = field(default_factory=dict)
    consents: list[ConsentRecord] = field(default_factory=list)
    epochs: list[tuple[str, int, str, datetime]] = field(default_factory=list)
    lifecycle: list[LifecycleEvent] = field(default_factory=list)
    secret_refs: dict[str, str] = field(default_factory=dict)
    disconnected_at: dict[str, datetime] = field(default_factory=dict)
    erasures: list[Tombstone] = field(default_factory=list)
    anchors: dict[str, LedgerAnchor] = field(default_factory=dict)
    # Re-entrant: gate_snapshot holds it across the public read methods.
    _lock: Any = field(default_factory=threading.RLock, repr=False)

    def add_binding(
        self, binding: Binding, secret_ref: str = "default"  # noqa: S107  # nosec
    ) -> None:
        """Seed a binding (tests). Real bindings come from the owner-run operator
        step (runbook section 2, "Create the connector binding", #1682).
        """
        with self._lock:
            self.bindings[(binding.owner_id, binding.provider)] = binding
            self.secret_refs[binding.id] = secret_ref

    def secret_ref(self, binding_id: str) -> str | None:
        """Return the binding's secret-store name (tests)."""
        with self._lock:
            return self.secret_refs.get(binding_id)

    def binding_secret_ref(self, owner_id: str, binding_id: str) -> str | None:
        """See :class:`ControlRepository`."""
        with self._lock:
            owned = any(
                b.id == binding_id and b.owner_id == owner_id
                for b in self.bindings.values()
            )
            return self.secret_refs.get(binding_id) if owned else None

    def tombstones(self, owner_id: str, provider: str) -> tuple[Tombstone, ...]:
        """See :class:`ControlRepository`."""
        with self._lock:
            return tuple(
                t
                for t in self.erasures
                if t.owner_id == owner_id and t.provider == provider
            )

    def ledger_anchor(self, owner_id: str) -> LedgerAnchor | None:
        """See :class:`ControlRepository`."""
        with self._lock:
            return self.anchors.get(owner_id)

    def record_consent(self, record: ConsentRecord) -> None:
        """Seed a consent row directly (tests)."""
        with self._lock:
            self.consents.append(record)

    def binding(self, owner_id: str, provider: str) -> Binding | None:
        """See :class:`ControlRepository`."""
        with self._lock:
            return self.bindings.get((owner_id, provider))

    def active_consent(self, owner_id: str, provider: str) -> ConsentRecord | None:
        """See :class:`ControlRepository`."""
        with self._lock:
            live = [
                c
                for c in self.consents
                if c.owner_id == owner_id
                and c.provider == provider
                and c.revoked_at is None
            ]
        return max(live, key=lambda c: _utc(c.approved_at)) if live else None

    def consent_version_exists(
        self, owner_id: str, provider: str, policy_version: str
    ) -> bool:
        """See :class:`ControlRepository`."""
        with self._lock:
            return any(
                c.owner_id == owner_id
                and c.provider == provider
                and c.policy_version == policy_version
                for c in self.consents
            )

    def current_epoch(self, owner_id: str) -> int:
        """See :class:`ControlRepository`."""
        with self._lock:
            return max((e[1] for e in self.epochs if e[0] == owner_id), default=0)

    def gate_snapshot(self, owner_id: str, provider: str) -> ControlSnapshot:
        """See :class:`ControlRepository` (one critical section)."""
        with self._lock:
            epoch = self.current_epoch(owner_id)
            return ControlSnapshot(
                epoch,
                self.binding(owner_id, provider),
                self.active_consent(owner_id, provider),
            )

    def commit_change(self, change: PolicyChange) -> int:
        """See :class:`ControlRepository`."""
        with self._lock:
            if change.expected_epoch is not None and change.expected_epoch != (
                self.current_epoch(change.owner_id)
            ):
                raise ControlError("policy epoch changed", kind="conflict")
            if change.binding_expected_state is not None:
                bound = self.bindings.get((change.owner_id, change.provider))
                if (
                    bound is None
                    or bound.id != change.binding_id
                    or bound.state != change.binding_expected_state
                ):
                    raise ControlError("connector state changed", kind="conflict")
            if change.revoke_active_consent:
                self.consents = [
                    (
                        replace(c, revoked_at=change.at)
                        if c.owner_id == change.owner_id
                        and c.provider == change.provider
                        and c.revoked_at is None
                        else c
                    )
                    for c in self.consents
                ]
            if change.new_consent is not None:
                self.consents.append(change.new_consent)
            if change.binding_id and change.binding_state:
                key = (change.owner_id, change.provider)
                current = self.bindings.get(key)
                if current is not None and current.id == change.binding_id:
                    self.bindings[key] = replace(current, state=change.binding_state)
                    if change.binding_secret_ref is not None:
                        self.secret_refs[current.id] = change.binding_secret_ref
                    if change.binding_disconnected:
                        self.disconnected_at[current.id] = change.at
            if change.lifecycle is not None:
                self.lifecycle.append(change.lifecycle)
            epoch = 1 + max(
                (e[1] for e in self.epochs if e[0] == change.owner_id), default=0
            )
            self.epochs.append((change.owner_id, epoch, change.reason_class, change.at))
            return epoch


@dataclass
class InMemoryJobQueue:
    """In-memory :class:`JobQueue`; records requests, never fetches."""

    requests: list[JobRequest] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def enqueue(self, request: JobRequest) -> None:
        """See :class:`JobQueue`."""
        with self._lock:
            self.requests.append(request)

    def get(self, owner_id: str, job_id: str) -> JobStatus | None:
        """See :class:`JobQueue`."""
        with self._lock:
            for r in self.requests:
                if r.job_id == job_id and r.owner_id == owner_id:
                    return JobStatus(r.job_id, r.state, r.queued_at)
        return None

    def count_queued(self, owner_id: str, provider: str) -> int:
        """See :class:`JobQueue`."""
        with self._lock:
            return sum(
                1
                for r in self.requests
                if r.owner_id == owner_id
                and r.provider == provider
                and r.state == "queued"
            )

    def last_success(
        self, owner_id: str, provider: str
    ) -> tuple[datetime | None, datetime | None]:
        """See :class:`JobQueue` (nothing has run offline)."""
        del owner_id, provider
        return None, None
