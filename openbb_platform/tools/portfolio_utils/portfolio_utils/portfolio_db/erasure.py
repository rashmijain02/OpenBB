"""Local erasure: preview, separate owner confirmation, tombstones (FS-039 #1580).

PRD 15.5 item 4, FR-044, FR-046, FR-060, AT-20. Local only: nothing here calls
SnapTrade or Fidelity; upstream revocation and vendor-workspace erasure stay
separate owner actions (:data:`~.connector_control.LIFECYCLE_TEXT`).

Flow:

1. **Preview** (:meth:`ErasureService.preview`): the owner sees the affected
   accounts (masked), the SnapTrade evidence in the source mirror (payloads and
   typed rows), the derived canonical outputs (SnapTrade-sourced facts,
   generations, lineage, receipts) and the backups, plus what is preserved (CSV,
   Bank of America and manual facts; original files are never touched). The
   preview body is hashed (``preview_sha256``) and a short-lived confirm token
   (HMAC over owner, provider and that hash) is issued.
2. **Confirm** (:meth:`ErasureService.confirm`), a separate request: the owner
   (session + CSRF at the route) sends the hash, the token and the word
   ``erase``. The preview is recomputed and must hash the same, so the owner
   confirms exactly what was shown (``preview_changed`` otherwise).
3. **Erase**: the tombstone goes to the ledger first (fence closes), then the
   policy epoch is bumped with an ``erase_request`` lifecycle event, then the
   store erases the scope and writes the tombstone row and the ledger tail
   anchor (#1637) in one transaction.

Preview and confirm refuse a ledger that does not extend the owner's DB anchor
(``ledger_truncated`` / ``ledger_replaced``), so a forged file is never appended
to and anchored.

Only ``actor="owner"`` is accepted; agents, MCP tools, schedules and
maintenance jobs are refused (``actor_not_owner``) before anything is read.
The binding must already be locally disconnected, which stops jobs and locks
the secret reference. Erasure is SnapTrade-scoped by construction: the stores
select rows by ``source_kind = 'snaptrade'`` or the binding id, never by
account, so CSV/BofA facts of the same accounts stay.

Logs carry counts and reason classes only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from ..import_wizard.masking import mask_label_in_place
from .connector_control import (
    LIFECYCLE_TEXT,
    ConnectorControl,
    ControlError,
    LifecycleEvent,
    PolicyChange,
    Tombstone,
)
from .erasure_ledger import (
    LedgerError,
    TombstoneLedger,
    anchor_refusal,
    secret_ref_digest,
    tail_anchor,
)

LOG = logging.getLogger("portfolio_utils.portfolio_db.erasure")

ERASE_CONFIRMATION = "erase"
CONFIRM_TTL = timedelta(minutes=10)
OWNER_ACTOR = "owner"
ERASABLE_SOURCE = "snaptrade"
BACKUP_ROLLING_DAYS = 30
_TOKEN_VERSION = "v1"  # noqa: S105  # nosec B105 (format tag, not a secret)

PRESERVED_TEXT = (
    "CSV imports, Bank of America data, manual entries and every original file "
    "or receipt stay untouched. Only SnapTrade-sourced data is erased."
)
RETAINED_TEXT = {
    "ingest_receipts": "kept as 'erased' receipts with counts only (audit)",
    "erasure_tombstones": "kept forever: stops erased data or access coming back",
    "connector_lifecycle_events": "kept (audit, no financial values)",
    "accounts": "local account identities, notes and portfolio assignments kept",
    "source_instruments": "provider instrument reference rows kept (no account data)",
}
BACKUP_TEXT = (
    "Encrypted connector backups roll over every 30 days. Backups taken before "
    "this erasure still hold the erased data until they expire; OpenBB cannot "
    "rewrite them. If one is restored, the erasure is re-applied from the "
    "tombstone ledger before any job or publication runs."
)


class ErasureRefused(ControlError):
    """A refused erasure request (``kind`` invalid / conflict / forbidden)."""

    def __init__(self, reason: str, kind: str = "conflict") -> None:
        super().__init__(f"erasure refused: {reason}", kind=kind)
        self.reason = reason


@dataclass(frozen=True)
class AccountRef:
    """An affected canonical account: opaque id and masked label only."""

    account_id: str
    label: str


@dataclass(frozen=True)
class ErasureScope:
    """What an erasure would touch: counts per table, never values."""

    accounts: tuple[AccountRef, ...] = ()
    evidence: Mapping[str, int] = field(default_factory=dict)
    derived: Mapping[str, int] = field(default_factory=dict)
    preserved: Mapping[str, int] = field(default_factory=dict)

    def total(self) -> int:
        """Rows the erasure would remove or shred."""
        return sum(self.evidence.values()) + sum(self.derived.values())


@dataclass(frozen=True)
class BackupEntry:
    """One catalogued encrypted backup (metadata only)."""

    backup_id: str
    created_at: datetime
    expires_at: datetime


class BackupCatalog(Protocol):
    """Lists the connector backups that may still hold the data."""

    def entries(self, owner_id: str) -> tuple[BackupEntry, ...]:
        """Return the owner's catalogued backups."""


class NoBackupCatalog:
    """No backup catalogue configured: the preview states the policy only."""

    def entries(self, owner_id: str) -> tuple[BackupEntry, ...]:
        """Return nothing (the policy text still applies)."""
        del owner_id
        return ()


class ErasureStore(Protocol):
    """Scope counting and the erasure transaction (MySQL or in memory)."""

    def scope(self, owner_id: str, provider: str, binding_id: str) -> ErasureScope:
        """Count what an erasure of the binding would touch (read only)."""

    def apply(self, tombstone: Tombstone, chain: Sequence[str]) -> dict[str, int]:
        """Erase the scope, insert the tombstone row and anchor the ledger
        ``chain`` atomically (refused if ``chain`` does not extend the anchor);
        idempotent.
        """


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def preview_digest(body: Mapping[str, Any]) -> str:
    """SHA-256 of the canonical JSON of a preview body."""
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ErasureService:
    """Preview, confirmation and execution of a local SnapTrade erasure."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        control: ConnectorControl,
        store: ErasureStore,
        ledger: TombstoneLedger,
        backups: BackupCatalog | None = None,
        clock: Callable[[], datetime] = _now,
        token_key: bytes | None = None,
    ) -> None:
        self.control = control
        self.store = store
        self.ledger = ledger
        self.backups = backups or NoBackupCatalog()
        self.clock = clock
        self._key = token_key or secrets.token_bytes(32)

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def _require_owner(actor: str) -> None:
        if actor != OWNER_ACTOR:
            # FS-039: no agent, MCP tool, schedule or maintenance task authorizes it
            LOG.warning("erasure refused: actor_not_owner")
            raise ErasureRefused("actor_not_owner", kind="forbidden")

    def _binding(self, owner_id: str, provider: str):
        binding = self.control.repo.binding(owner_id, provider)
        if binding is None or binding.owner_id != owner_id:
            raise ErasureRefused("connector_not_configured")
        if any(
            t.binding_id == binding.id
            for t in self.control.repo.tombstones(owner_id, provider)
        ):
            raise ErasureRefused("already_erased")
        # A tombstone in the ledger but not in the DB is an erasure that did not
        # finish (or a restored DB). Never mint a second tombstone for the same
        # binding: the DB keeps one per (owner, binding), so the first could
        # never be re-applied and the fence would stay closed for good. The
        # operator finishes it with ``python -m ...erasure_ledger --reapply``.
        try:
            entries, chain = self.ledger.state()
        except LedgerError as exc:
            raise ErasureRefused(exc.code) from None
        # #1637: never append to (and anchor) a truncated or replaced ledger
        reason = anchor_refusal(chain, self.control.repo.ledger_anchor(owner_id))
        if reason:
            raise ErasureRefused(reason)
        pending = any(
            t.owner_id == owner_id
            and t.provider == provider
            and t.binding_id == binding.id
            for t in entries
        )
        if pending:
            raise ErasureRefused("erasure_pending")
        if binding.state != "disconnected":
            raise ErasureRefused("disconnect_first")
        return binding

    def _body(self, owner_id: str, provider: str) -> dict[str, Any]:
        binding = self._binding(owner_id, provider)
        scope = self.store.scope(owner_id, provider, binding.id)
        now = _utc(self.clock())
        backups = [
            {
                "backup_id": b.backup_id,
                "created_at": _utc(b.created_at).isoformat(),
                "expires_at": _utc(b.expires_at).isoformat(),
            }
            for b in self.backups.entries(owner_id)
            if _utc(b.expires_at) > now
        ]
        return {
            "provider": provider,
            "binding_id": binding.id,
            "policy_epoch": self.control.current_epoch(owner_id),
            "accounts": [
                {
                    "account_id": a.account_id,
                    "label": mask_label_in_place(a.label) or "",
                }
                for a in sorted(scope.accounts, key=lambda a: a.account_id)
            ],
            "evidence": dict(sorted(scope.evidence.items())),
            "derived": dict(sorted(scope.derived.items())),
            "preserved": {
                "summary": PRESERVED_TEXT,
                "counts": dict(sorted(scope.preserved.items())),
            },
            "retained": RETAINED_TEXT,
            "backups": {
                "rolling_days": BACKUP_ROLLING_DAYS,
                "policy": BACKUP_TEXT,
                "entries": backups,
            },
            "upstream": {
                "upstream_revoke": LIFECYCLE_TEXT["upstream_revoke"]["effect"],
                "vendor_erase": LIFECYCLE_TEXT["vendor_erase"]["effect"],
            },
        }

    def _sign(self, owner_id: str, provider: str, digest: str, issued: int) -> str:
        msg = f"{_TOKEN_VERSION}|{owner_id}|{provider}|{digest}|{issued}".encode()
        mac = hmac.new(self._key, msg, hashlib.sha256).hexdigest()
        return f"{_TOKEN_VERSION}.{issued}.{mac}"

    def _check_token(
        self, owner_id: str, provider: str, digest: str, token: str
    ) -> None:
        parts = token.split(".") if isinstance(token, str) else []
        if len(parts) != 3 or parts[0] != _TOKEN_VERSION or not parts[1].isdigit():
            raise ErasureRefused("token_invalid", kind="invalid")
        issued = int(parts[1])
        want = self._sign(owner_id, provider, digest, issued)
        if not hmac.compare_digest(want.encode(), token.encode()):
            raise ErasureRefused("token_invalid", kind="invalid")
        now = int(_utc(self.clock()).timestamp())
        if issued > now or now - issued > int(CONFIRM_TTL.total_seconds()):
            raise ErasureRefused("token_expired")

    # -- API ---------------------------------------------------------------------
    def preview(self, owner_id: str, provider: str, actor: str) -> dict[str, Any]:
        """Return the erasure preview, its hash and a confirm token."""
        self._require_owner(actor)
        body = self._body(owner_id, provider)
        digest = preview_digest(body)
        issued = int(_utc(self.clock()).timestamp())
        LOG.info(
            "erasure preview: %d accounts, %d evidence rows, %d derived rows",
            len(body["accounts"]),
            sum(body["evidence"].values()),
            sum(body["derived"].values()),
        )
        return {
            "preview": body,
            "preview_sha256": digest,
            "confirm_token": self._sign(owner_id, provider, digest, issued),
            "confirmation_word": ERASE_CONFIRMATION,
            "expires_at": datetime.fromtimestamp(
                issued + int(CONFIRM_TTL.total_seconds()), timezone.utc
            ).isoformat(),
        }

    def confirm(  # pylint: disable=too-many-arguments
        self,
        owner_id: str,
        provider: str,
        actor: str,
        preview_sha256: str,
        confirm_token: str,
        confirm: str | None,
    ) -> dict[str, Any]:
        """Erase after a separate, explicit owner confirmation of one preview."""
        self._require_owner(actor)
        if confirm != ERASE_CONFIRMATION:
            raise ErasureRefused("confirmation_required", kind="invalid")
        if not isinstance(preview_sha256, str) or len(preview_sha256) != 64:
            raise ErasureRefused("preview_required", kind="invalid")
        self._check_token(owner_id, provider, preview_sha256, confirm_token)
        body = self._body(owner_id, provider)
        if not hmac.compare_digest(preview_digest(body), preview_sha256):
            raise ErasureRefused("preview_changed")
        if body["derived"].get("blocked_shared_activities"):
            # refused before the ledger and the epoch change: nothing happens
            raise ErasureRefused("shared_activity_effective")
        binding_id = body["binding_id"]
        now = _utc(self.clock())
        tombstone = Tombstone(
            id=str(uuid.uuid4()),
            owner_id=owner_id,
            provider=provider,
            binding_id=binding_id,
            secret_ref_sha256=secret_ref_digest(
                self.control.repo.binding_secret_ref(owner_id, binding_id)
            ),
            preview_sha256=preview_sha256,
            erased_at=now,
        )
        # 1. ledger first: from here the restore fence is closed until the DB
        #    holds the tombstone too (a crash below fails closed).
        chain = self.ledger.append(tombstone)
        # 2. epoch bump + audit event: every queued or in-flight job goes stale.
        self.control.repo.commit_change(
            PolicyChange(
                owner_id=owner_id,
                provider=provider,
                reason_class="erased",
                at=now,
                binding_id=binding_id,
                # No state write: the binding stays ``disconnected`` (MySQL
                # reports 0 affected rows for a same-value CAS). The store
                # re-checks ``disconnected`` under lock in its transaction.
                lifecycle=LifecycleEvent(
                    owner_id, binding_id, "erase_request", "owner", now, "erased"
                ),
            )
        )
        # 3. erase + tombstone row, one transaction (idempotent on replay)
        try:
            counts = self.store.apply(tombstone, chain)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning("erasure incomplete: %s", type(exc).__name__)
            return {
                "status": "incomplete",
                "tombstone_id": tombstone.id,
                "error_class": getattr(exc, "reason", type(exc).__name__),
                "erased": {},
                "notice": (
                    "The erasure is recorded and every job stays fenced; run the "
                    "tombstone re-apply to finish it."
                ),
                "upstream_revoked": False,
                "vendor_data_erased": False,
            }
        LOG.info("erasure complete: %d rows", sum(counts.values()))
        return {
            "status": "erased",
            "tombstone_id": tombstone.id,
            "erased": dict(sorted(counts.items())),
            "backups": BACKUP_TEXT,
            "upstream_revoked": False,
            "vendor_data_erased": False,
            "notice": LIFECYCLE_TEXT["vendor_erase"]["effect"],
        }


# ---- in-memory store (tests, unconfigured deployments) -----------------------


@dataclass
class MemRow:
    """A synthetic row: where it lives, who owns it, which source made it."""

    table: str
    owner_id: str
    source_kind: str
    binding_id: str | None = None
    account_id: str | None = None
    label: str = ""


@dataclass
class InMemoryErasureStore:
    """:class:`ErasureStore` over :class:`MemRow` lists (offline tests).

    ``mirror`` rows are scoped by binding (evidence), ``canonical`` rows by
    owner and ``source_kind`` (derived). Tombstones go to the control
    repository, as the MySQL store writes ``erasure_tombstones``.
    """

    repo: Any  # InMemoryControlRepository
    mirror: list[MemRow] = field(default_factory=list)
    canonical: list[MemRow] = field(default_factory=list)
    accounts: dict[str, str] = field(default_factory=dict)
    fail: bool = False

    def _scoped(self, owner_id: str, binding_id: str):
        ev = [r for r in self.mirror if r.binding_id == binding_id]
        der = [
            r
            for r in self.canonical
            if r.owner_id == owner_id and r.source_kind == ERASABLE_SOURCE
        ]
        return ev, der

    def scope(self, owner_id: str, provider: str, binding_id: str) -> ErasureScope:
        """See :class:`ErasureStore`."""
        del provider
        ev, der = self._scoped(owner_id, binding_id)
        accounts = {r.account_id for r in der if r.account_id}
        kept = [
            r
            for r in self.canonical
            if r.owner_id == owner_id and r.source_kind != ERASABLE_SOURCE
        ]
        return ErasureScope(
            accounts=tuple(
                AccountRef(a, self.accounts.get(a, "")) for a in sorted(accounts)
            ),
            evidence=_count(ev),
            derived=_count(der),
            preserved=_count(kept),
        )

    def apply(self, tombstone: Tombstone, chain: Sequence[str]) -> dict[str, int]:
        """See :class:`ErasureStore`."""
        if self.fail:
            raise RuntimeError("simulated failure")
        anchored = self.repo.anchors.get(tombstone.owner_id)
        reason = anchor_refusal(chain, anchored)
        if reason:
            raise ErasureRefused(reason)
        ev, der = self._scoped(tombstone.owner_id, tombstone.binding_id)
        gone = {id(r) for r in (*ev, *der)}
        self.mirror = [r for r in self.mirror if id(r) not in gone]
        self.canonical = [r for r in self.canonical if id(r) not in gone]
        # one tombstone per (owner, binding), as the MySQL UNIQUE key
        if not any(
            (t.owner_id, t.binding_id) == (tombstone.owner_id, tombstone.binding_id)
            for t in self.repo.erasures
        ):
            self.repo.erasures.append(tombstone)
        tail = tail_anchor(chain)
        if anchored is None or tail.entry_count > anchored.entry_count:
            self.repo.anchors[tombstone.owner_id] = tail
        return {**_count(ev), **_count(der)}

    def anchor(self, owner_id: str, chain: Sequence[str]) -> bool:
        """First anchor only (``erasure_ledger --anchor``); never moves one."""
        if owner_id in self.repo.anchors:
            return False
        self.repo.anchors[owner_id] = tail_anchor(chain)
        return True


def _count(rows: list[MemRow]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        out[r.table] = out.get(r.table, 0) + 1
    return out
