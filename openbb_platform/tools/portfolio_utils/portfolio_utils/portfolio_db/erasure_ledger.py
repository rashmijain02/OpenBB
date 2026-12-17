"""Erasure tombstone ledger and backup-restore fence (FS-039 #1580, PRD 15.4, 21).

A confirmed local erasure leaves a :class:`~.connector_control.Tombstone` in
two places:

* the ``erasure_tombstones`` table (``migrate_erasure``), written in the same
  transaction as the deletions, and
* this **ledger**: an append-only JSON-lines file outside every database and
  outside the connector backups (``PDP_ERASURE_LEDGER``, an absolute path the
  owner creates once with :meth:`TombstoneLedger.create`). It is written
  *before* the database erasure, so a crash in between leaves the fence closed.

A database restored from a backup taken before the erasure lacks the tombstone
row, and may hold the erased rows and a ``ready`` binding with the old secret
reference. The **restore fence** (:func:`fence_refusal`) compares the ledger with
the database: while any ledger tombstone of the owner is missing from the
database, the worker fetches nothing and the publishers publish nothing
(``restore_fence_closed``). Only :func:`reapply` opens it again; it re-locks the
binding and re-runs the erasure recorded in the ledger. It never widens the
scope: it replays exactly what the owner confirmed (no new authorization).

:func:`tombstone_refusal` is the resurrection guard: a binding id or a secret
reference name (by SHA-256) that was erased is refused forever, even when a
restored row says ``ready``.

Each ledger line chains the SHA-256 of the previous line, so an edited,
reordered or truncated-in-the-middle file is ``ledger_corrupt``; a missing or
unreadable file is ``ledger_missing``. Both fail closed. Lines hold ids,
digests and timestamps only, never values or secret names.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .connector_control import (
    LOCKED_SECRET_PREFIX,
    ControlRepository,
    LifecycleEvent,
    PolicyChange,
    Tombstone,
)

LOG = logging.getLogger("portfolio_utils.portfolio_db.erasure_ledger")

LEDGER_ENV = "PDP_ERASURE_LEDGER"
_HEADER = {"kind": "pdp_erasure_ledger", "v": 1}
_GENESIS = hashlib.sha256(b"pdp_erasure_ledger:v1").hexdigest()
_HEX64 = frozenset("0123456789abcdef")
_LOCK = threading.Lock()


class LedgerError(RuntimeError):
    """The ledger cannot be trusted; ``code`` is a reason class, never a value."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def secret_ref_digest(secret_ref: str | None) -> str:
    """SHA-256 of a secret-store *name* (the ``locked:`` prefix removed)."""
    name = secret_ref or ""
    if name.startswith(LOCKED_SECRET_PREFIX):
        name = name[len(LOCKED_SECRET_PREFIX) :]
    return hashlib.sha256(name.encode("utf-8")).hexdigest() if name else ""


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _record(t: Tombstone) -> dict[str, Any]:
    rec = asdict(t)
    rec["erased_at"] = t.erased_at.astimezone(timezone.utc).isoformat()
    return rec


def _tombstone(rec: Mapping[str, Any]) -> Tombstone:
    keys = {
        "id",
        "owner_id",
        "provider",
        "binding_id",
        "secret_ref_sha256",
        "preview_sha256",
        "erased_at",
    }
    if set(rec) != keys or not all(isinstance(rec[k], str) for k in keys):
        raise LedgerError("ledger_corrupt")
    for k in ("secret_ref_sha256", "preview_sha256"):
        if rec[k] and (len(rec[k]) != 64 or not set(rec[k]) <= _HEX64):
            raise LedgerError("ledger_corrupt")
    try:
        at = datetime.fromisoformat(rec["erased_at"])
    except ValueError:
        raise LedgerError("ledger_corrupt") from None
    return Tombstone(**{**rec, "erased_at": at})


class TombstoneLedger:
    """Append-only, hash-chained tombstone file (one JSON object per line)."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        if not self.path.is_absolute():
            raise LedgerError("ledger_unconfigured")

    @classmethod
    def create(cls, path: str | os.PathLike[str]) -> TombstoneLedger:
        """Create an empty ledger; refuses to overwrite an existing file."""
        ledger = cls(path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(ledger.path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(_canon({**_HEADER, "h": _GENESIS}) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return ledger

    def _lines(self) -> list[dict[str, Any]]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            raise LedgerError("ledger_missing") from None
        out: list[dict[str, Any]] = []
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                raise LedgerError("ledger_corrupt") from None
            if not isinstance(obj, dict):
                raise LedgerError("ledger_corrupt")
            out.append(obj)
        return out

    def _verified(self) -> tuple[list[Tombstone], str]:
        lines = self._lines()
        if not lines or lines[0] != {**_HEADER, "h": _GENESIS}:
            raise LedgerError("ledger_corrupt")
        prev, out = _GENESIS, []
        for seq, obj in enumerate(lines[1:], start=1):
            if set(obj) != {"seq", "prev", "t", "h"} or obj["seq"] != seq:
                raise LedgerError("ledger_corrupt")
            if obj["prev"] != prev or not isinstance(obj["t"], dict):
                raise LedgerError("ledger_corrupt")
            digest = hashlib.sha256((prev + _canon(obj["t"])).encode()).hexdigest()
            if obj["h"] != digest:
                raise LedgerError("ledger_corrupt")
            out.append(_tombstone(obj["t"]))
            prev = digest
        return out, prev

    def entries(self) -> tuple[Tombstone, ...]:
        """Every tombstone, after verifying the whole chain (fails closed)."""
        return tuple(self._verified()[0])

    def append(self, tombstone: Tombstone) -> None:
        """Append ``tombstone`` durably (flush + fsync); idempotent by id."""
        with _LOCK:
            entries, prev = self._verified()
            if any(t.id == tombstone.id for t in entries):
                return
            rec = _record(tombstone)
            digest = hashlib.sha256((prev + _canon(rec)).encode()).hexdigest()
            line = {"seq": len(entries) + 1, "prev": prev, "t": rec, "h": digest}
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(_canon(line) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        LOG.info("erasure ledger: tombstone appended (%d total)", len(entries) + 1)


def ledger_from_env(env: Mapping[str, str] | None = None) -> TombstoneLedger:
    """Return the ledger named by ``PDP_ERASURE_LEDGER`` or raise (fail closed)."""
    raw = (os.environ if env is None else env).get(LEDGER_ENV, "").strip()
    if not raw:
        raise LedgerError("ledger_unconfigured")
    return TombstoneLedger(raw)


def fence_refusal(
    ledger: Iterable[Tombstone], owner_id: str, db_tombstone_ids: Iterable[str]
) -> str | None:
    """``restore_fence_closed`` while a ledger tombstone is missing from the DB."""
    present = set(db_tombstone_ids)
    missing = [t.id for t in ledger if t.owner_id == owner_id and t.id not in present]
    return "restore_fence_closed" if missing else None


def tombstone_refusal(
    tombstones: Iterable[Tombstone],
    owner_id: str,
    binding_id: str | None,
    secret_ref: str | None = None,
) -> str | None:
    """Return why an erased binding or credential name may not be used."""
    digest = secret_ref_digest(secret_ref)
    for t in tombstones:
        if t.owner_id != owner_id:
            continue
        if binding_id is not None and t.binding_id == binding_id:
            return "connector_erased"
        if digest and t.secret_ref_sha256 == digest:
            return "credential_erased"
    return None


def connector_refusal(
    ledger: TombstoneLedger | None,
    repo: ControlRepository,
    owner_id: str,
    provider: str,
    binding_id: str | None,
    secret_ref: str | None = None,
) -> str | None:
    """Gate a worker job: restore fence first, then the resurrection guard.

    ``ledger`` None means the deployment has no ledger configured: refused
    (``ledger_unconfigured``), so jobs never run before the fence exists.
    """
    if ledger is None:
        return "ledger_unconfigured"
    try:
        entries = ledger.entries()
    except LedgerError as exc:
        return exc.code
    db = repo.tombstones(owner_id, provider)
    reason = fence_refusal(
        (t for t in entries if t.provider == provider), owner_id, (t.id for t in db)
    )
    if reason:
        return reason
    return tombstone_refusal((*entries, *db), owner_id, binding_id, secret_ref)


class ErasureApplier(Protocol):
    """What :func:`reapply` needs from the erasure store (``erasure.ErasureStore``)."""

    def apply(self, tombstone: Tombstone) -> dict[str, int]:
        """Erase the tombstone's scope and record it; idempotent."""


@dataclass(frozen=True)
class ReapplyReport:
    """Counts only: tombstones pending, re-applied, and rows erased again."""

    pending: int
    reapplied: int
    erased_rows: int


def reapply(
    ledger: TombstoneLedger,
    repo: ControlRepository,
    store: ErasureApplier,
    owner_id: str,
    provider: str,
    apply: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> ReapplyReport:
    """Re-apply ledger tombstones missing from the DB (after a restore).

    Dry run unless ``apply``. For each missing tombstone it first locks the
    restored binding (disconnected, consent revoked, ``locked:`` secret
    reference, epoch bump), then re-runs the erasure through ``store`` (which
    writes the tombstone row in the same transaction as the deletions). The
    fence opens only when every ledger tombstone is in the DB again.
    """
    present = {t.id for t in repo.tombstones(owner_id, provider)}
    pending = [
        t
        for t in ledger.entries()
        if t.owner_id == owner_id and t.provider == provider and t.id not in present
    ]
    if not apply:
        return ReapplyReport(len(pending), 0, 0)
    erased = 0
    for t in pending:
        binding = repo.binding(owner_id, provider)
        if binding is not None and binding.id == t.binding_id:
            ref = repo.binding_secret_ref(owner_id, binding.id) or binding.id
            if not ref.startswith(LOCKED_SECRET_PREFIX):
                ref = f"{LOCKED_SECRET_PREFIX}{ref[:64]}"
            now = clock()
            repo.commit_change(
                PolicyChange(
                    owner_id=owner_id,
                    provider=provider,
                    reason_class="erasure_reapplied",
                    at=now,
                    revoke_active_consent=True,
                    binding_id=binding.id,
                    binding_state="disconnected",
                    binding_secret_ref=ref,
                    binding_disconnected=True,
                    lifecycle=LifecycleEvent(
                        owner_id,
                        binding.id,
                        "erase_request",
                        "system",
                        now,
                        "reapplied",
                    ),
                )
            )
        counts = store.apply(t)
        erased += sum(counts.values())
    LOG.info("erasure ledger: %d tombstones re-applied", len(pending))
    return ReapplyReport(len(pending), len(pending), erased)
