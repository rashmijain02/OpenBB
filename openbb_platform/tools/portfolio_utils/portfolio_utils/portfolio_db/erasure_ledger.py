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

Matching is by ``(owner, binding_id)``, never by tombstone id: the database
keeps one tombstone per binding, so a binding is "erased" once any row for it
exists. A second confirm for a binding the ledger already names is refused
(``erasure_pending``) until :func:`reapply` finishes the first one.

**Tail anchor (#1637).** The chain alone proves the file is internally
consistent, not that it is complete or current: a truncated tail, a rollback
to an older copy (a prefix of the true chain) or a replacement by another valid
ledger (a fresh empty one included) would each reopen the fence for the lost
tombstones. So every erasure transaction also writes the owner's
:class:`LedgerAnchor` (entry count and chain hash of the ledger it appended to)
to ``erasure_ledger_anchors`` (``migrate_erasure_hardening``), in the same
transaction as the tombstone row. Every fence (:func:`anchor_refusal`) then
requires the file to *extend* the anchor: at least ``entry_count`` entries, and
the chain hash after exactly ``entry_count`` entries equal to ``tail_sha256``.
A shorter file is ``ledger_truncated`` (truncation or rollback to an older
prefix); a different hash at that position is ``ledger_replaced``. Both fail
closed. A database restored from an older backup carries an older anchor, which
the current file still extends, so the restore fence works as before. The anchor
only moves forward (``BEFORE UPDATE`` trigger) and is never deleted.

**Backfill.** An owner erased before #1637 has tombstones but no anchor, so
:func:`anchor_refusal` refuses nothing for them until their next erasure.
``--anchor`` (dry run unless ``--apply``, runs as ``pdp_eraser``) verifies the
chain, requires every DB tombstone of the owner to be in the file, and then
writes :func:`tail_anchor` of the current chain only when the owner has no
anchor row. It never moves an existing anchor (the trigger would refuse a
backwards move anyway).

**Residual risk.** Rolling back *both* the database (to a backup) and the file
(to the matching prefix) is not detected; nor is the loss of a ledger line
whose erasure never reached the database (an ``incomplete`` erasure). Someone
holding both the ``pdp_eraser`` credentials and write access to the ledger
file (the import-wizard process has both) could append forged lines and move
the anchor forward; they cannot delete tombstones or roll the database back,
so the restore fence still holds for every real tombstone. Keep the
ledger in an owner-only directory outside the database and its backups,
read-only for the worker, with an independent copy elsewhere.

Secret-reference names are at most 64 characters (``_SECRET_REF_RE``); a
longer legacy name is cut to 64 when it is locked (``locked:<first 64>``), so
its tombstone digest covers those 64 characters only and the
``credential_erased`` check would not match the full name. The binding-id
check (``connector_erased``) still applies.

Operator CLI (dry run unless ``--apply``)::

    python -m portfolio_utils.portfolio_db.erasure_ledger --create
    python -m portfolio_utils.portfolio_db.erasure_ledger --owner <uuid>
    python -m portfolio_utils.portfolio_db.erasure_ledger --owner <uuid> --reapply [--apply]
    python -m portfolio_utils.portfolio_db.erasure_ledger --owner <uuid> --anchor [--apply]

Every ``--owner`` call is bound to the owner like ``connector_cli`` (#1646,
#1696): ``--owner`` must equal ``IMPORT_WIZARD_OWNER_ID`` (refused
``owner_unconfigured`` / ``owner_mismatch`` otherwise). ``--provider`` takes
the connector providers only.
"""

# CLI: prints are its output (counts and reason classes only).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .connector_control import (
    LOCKED_SECRET_PREFIX,
    PROVIDERS,
    ControlRepository,
    LedgerAnchor,
    LifecycleEvent,
    PolicyChange,
    Tombstone,
)
from .operator_auth import Refused, check_owner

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


def anchor_refusal(chain: Sequence[str], anchor: LedgerAnchor | None) -> str | None:
    """Return why the ledger does not extend the DB ``anchor`` (``None`` if it does).

    ``chain[i]`` is the chain hash after ``i`` entries (``chain[0]`` the
    genesis), as :meth:`TombstoneLedger.chain` returns it. No anchor yet (no
    erasure ever committed for the owner) refuses nothing.
    """
    if anchor is None:
        return None
    if anchor.entry_count < 0 or anchor.entry_count >= len(chain):
        return "ledger_truncated"
    if chain[anchor.entry_count] != anchor.tail_sha256:
        return "ledger_replaced"
    return None


def tail_anchor(chain: Sequence[str]) -> LedgerAnchor:
    """Return the anchor for the whole of ``chain`` (its last entry)."""
    if not chain:
        raise LedgerError("ledger_corrupt")
    return LedgerAnchor(len(chain) - 1, chain[-1])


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

    def _verified(self) -> tuple[list[Tombstone], list[str]]:
        """Return the tombstones and the chain hashes (``[genesis, h1, ...]``)."""
        lines = self._lines()
        if not lines or lines[0] != {**_HEADER, "h": _GENESIS}:
            raise LedgerError("ledger_corrupt")
        prev, out, chain = _GENESIS, [], [_GENESIS]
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
            chain.append(digest)
        return out, chain

    def entries(self) -> tuple[Tombstone, ...]:
        """Every tombstone, after verifying the whole chain (fails closed)."""
        return tuple(self._verified()[0])

    def state(self) -> tuple[tuple[Tombstone, ...], tuple[str, ...]]:
        """Tombstones and chain hashes from one verified read (fails closed)."""
        entries, chain = self._verified()
        return tuple(entries), tuple(chain)

    def chain(self) -> tuple[str, ...]:
        """Chain hashes ``[genesis, h1, ..., hN]`` (``chain[i]`` after ``i`` entries)."""
        return self.state()[1]

    def append(self, tombstone: Tombstone) -> tuple[str, ...]:
        """Append ``tombstone`` durably (flush + fsync); idempotent by id.

        Returns the chain after the append, so the caller can anchor its tail in
        the DB in the erasure transaction.
        """
        with _LOCK:
            entries, chain = self._verified()
            if any(t.id == tombstone.id for t in entries):
                return tuple(chain)
            prev = chain[-1]
            rec = _record(tombstone)
            digest = hashlib.sha256((prev + _canon(rec)).encode()).hexdigest()
            line = {"seq": len(entries) + 1, "prev": prev, "t": rec, "h": digest}
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(_canon(line) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        LOG.info("erasure ledger: tombstone appended (%d total)", len(entries) + 1)
        return (*chain, digest)


def ledger_from_env(env: Mapping[str, str] | None = None) -> TombstoneLedger:
    """Return the ledger named by ``PDP_ERASURE_LEDGER`` or raise (fail closed)."""
    raw = (os.environ if env is None else env).get(LEDGER_ENV, "").strip()
    if not raw:
        raise LedgerError("ledger_unconfigured")
    return TombstoneLedger(raw)


def pending(
    ledger: Iterable[Tombstone], owner_id: str, db_binding_ids: Iterable[str]
) -> list[Tombstone]:
    """Ledger tombstones of ``owner_id`` whose binding has no DB tombstone.

    Matched by ``(owner, binding_id)``, never by tombstone id: the DB holds one
    tombstone per binding (``UNIQUE (owner_id, binding_id)``), so a second
    ledger line for the same binding is satisfied by whichever row is there.
    The first line per binding is returned (the one the owner confirmed first).
    """
    present = set(db_binding_ids)
    out: dict[str, Tombstone] = {}
    for t in ledger:
        if t.owner_id == owner_id and t.binding_id not in present:
            out.setdefault(t.binding_id, t)
    return list(out.values())


def fence_refusal(
    ledger: Iterable[Tombstone], owner_id: str, db_binding_ids: Iterable[str]
) -> str | None:
    """``restore_fence_closed`` while a ledger binding has no DB tombstone."""
    return "restore_fence_closed" if pending(ledger, owner_id, db_binding_ids) else None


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
        entries, chain = ledger.state()
    except LedgerError as exc:
        return exc.code
    reason = anchor_refusal(chain, repo.ledger_anchor(owner_id))
    if reason:
        return reason
    db = repo.tombstones(owner_id, provider)
    reason = fence_refusal(
        (t for t in entries if t.provider == provider),
        owner_id,
        (t.binding_id for t in db),
    )
    if reason:
        return reason
    return tombstone_refusal((*entries, *db), owner_id, binding_id, secret_ref)


class ErasureApplier(Protocol):
    """What :func:`reapply` needs from the erasure store (``erasure.ErasureStore``)."""

    def apply(self, tombstone: Tombstone, chain: Sequence[str]) -> dict[str, int]:
        """Erase the tombstone's scope, record it and anchor ``chain``; idempotent."""


class AnchorWriter(Protocol):
    """What ``--anchor`` needs from the erasure store (``pdp_eraser``)."""

    def anchor(self, owner_id: str, chain: Sequence[str]) -> bool:
        """Insert the first anchor of ``owner_id``; ``False`` if one exists."""


def missing_from_ledger(
    ledger: Iterable[Tombstone], owner_id: str, db: Iterable[Tombstone]
) -> int:
    """Count DB tombstones of ``owner_id`` whose binding the file does not name.

    A complete ledger names every erased binding; a missing one means the
    file was truncated, rolled back or replaced, and must never be anchored.
    """
    named = {(t.owner_id, t.binding_id) for t in ledger}
    return sum(
        1
        for t in db
        if t.owner_id == owner_id and (owner_id, t.binding_id) not in named
    )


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

    Refuses (:class:`LedgerError`) a ledger that does not extend the owner's
    DB anchor (#1637): re-applying from a truncated, rolled-back or replaced
    file would anchor the forged tail.
    """
    entries, chain = ledger.state()
    reason = anchor_refusal(chain, repo.ledger_anchor(owner_id))
    if reason:
        raise LedgerError(reason)
    todo = pending(
        (t for t in entries if t.provider == provider),
        owner_id,
        (t.binding_id for t in repo.tombstones(owner_id, provider)),
    )
    if not apply:
        return ReapplyReport(len(todo), 0, 0)
    erased = 0
    for t in todo:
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
        counts = store.apply(t, chain)
        erased += sum(counts.values())
    LOG.info("erasure ledger: %d tombstones re-applied", len(todo))
    return ReapplyReport(len(todo), len(todo), erased)


# ---- operator CLI -----------------------------------------------------------

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def main(  # noqa: PLR0911  # pylint: disable=too-many-return-statements
    argv: list[str] | None = None,
    *,
    repo: ControlRepository | None = None,
    store: ErasureApplier | None = None,
    out: Callable[[str], None] = print,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Operator CLI: ledger status (default), ``--create``, ``--reapply [--apply]``,
    ``--anchor [--apply]``.

    Dry run unless ``--apply``. Prints one JSON object (#1695): counts and
    reason classes only; ``{"refused": code}`` exits 2, ``{"error": code}`` 1. The
    erasure and the anchor backfill run as ``pdp_eraser`` (``PDP_ERASER_DB_*``);
    the tombstone and anchor reads and the binding lock go through the control
    plane (``PDP_PORTFOLIO_DB_*``, a ``pdp_owner_control`` user). ``--owner``
    must be ``IMPORT_WIZARD_OWNER_ID`` (``environ``, default ``os.environ``).
    ``repo`` and ``store`` are injectable for tests.
    """
    parser = argparse.ArgumentParser(
        prog="python -m portfolio_utils.portfolio_db.erasure_ledger",
        description="Erasure ledger status, creation and re-apply (dry run by "
        "default).",
    )
    parser.add_argument("--owner", help="owner id (UUID)")
    parser.add_argument("--provider", default="snaptrade", choices=sorted(PROVIDERS))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--create", action="store_true", help="create the ledger")
    action.add_argument(
        "--reapply", action="store_true", help="re-apply tombstones missing in the DB"
    )
    action.add_argument(
        "--anchor",
        action="store_true",
        help="anchor the ledger tail for an owner with no anchor yet (#1637)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="execute (--reapply / --anchor)"
    )
    args = parser.parse_args(argv)
    try:
        ledger = ledger_from_env()
    except LedgerError as exc:
        _emit(out, refused=exc.code)
        return 2
    if args.create:
        try:
            TombstoneLedger.create(ledger.path)
        except FileExistsError:
            _emit(out, refused="ledger_exists")
            return 2
        except OSError as exc:
            _emit(out, error=type(exc).__name__)
            return 1
        _emit(out, action="create", tombstones=0)
        return 0
    if args.apply and not (args.reapply or args.anchor):
        _emit(out, refused="apply_needs_reapply_or_anchor")
        return 2
    if not args.owner or not _UUID.match(args.owner):
        _emit(out, refused="invalid_owner")
        return 2
    try:
        check_owner(args.owner, os.environ if environ is None else environ)
    except Refused as exc:
        _emit(out, refused=exc.code)
        return 2
    try:
        all_entries, chain = ledger.state()
    except LedgerError as exc:
        _emit(out, refused=exc.code)
        return 2
    entries = [t for t in all_entries if t.provider == args.provider]
    try:
        repo = repo or _control_repo()
        reason = anchor_refusal(chain, repo.ledger_anchor(args.owner))
        if reason:
            _emit(out, refused=reason)
            return 2
        if args.anchor:
            return _anchor_action(args, all_entries, chain, repo, store, out)
        todo = pending(
            entries,
            args.owner,
            (t.binding_id for t in repo.tombstones(args.owner, args.provider)),
        )
        mine = sum(1 for t in entries if t.owner_id == args.owner)
        if not args.reapply:
            _emit(
                out,
                action="status",
                tombstones=mine,
                pending=len(todo),
                fence="closed" if todo else "open",
            )
            return 0
        if not args.apply:
            _emit(out, action="reapply", dry_run=True, pending=len(todo))
            return 0
        report = reapply(
            ledger, repo, store or _eraser_store(), args.owner, args.provider, True
        )
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        _emit(out, error=getattr(exc, "reason", None) or type(exc).__name__)
        return 1
    _emit(
        out,
        action="reapply",
        dry_run=False,
        reapplied=report.reapplied,
        erased_rows=report.erased_rows,
    )
    return 0


def _anchor_action(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    args: argparse.Namespace,
    entries: Sequence[Tombstone],
    chain: Sequence[str],
    repo: ControlRepository,
    store: Any,
    out: Callable[[str], None],
) -> int:
    """``--anchor``: write the first anchor of an owner erased before #1637."""
    if repo.ledger_anchor(args.owner) is not None:
        _emit(out, action="anchor", anchor="present_unchanged")  # never moved here
        return 0
    db = repo.tombstones(args.owner, args.provider)
    if missing_from_ledger(entries, args.owner, db):
        _emit(out, refused="ledger_incomplete")
        return 2
    tail = tail_anchor(chain)
    if not args.apply:
        _emit(out, action="anchor", dry_run=True, entries=tail.entry_count)
        return 0
    writer: AnchorWriter = store or _eraser_store()
    if not writer.anchor(args.owner, chain):
        _emit(out, action="anchor", anchor="present_unchanged")
        return 0
    _emit(out, action="anchor", dry_run=False, entries=tail.entry_count)
    return 0


def _emit(out: Callable[[str], None], **body: Any) -> None:
    """Print one JSON object (#1695), like the other PDP operator CLIs."""
    out(json.dumps(body, sort_keys=True))


def _control_repo() -> ControlRepository:
    # pylint: disable=import-outside-toplevel
    from .connector_control_mysql import MySqlControlRepository  # noqa: PLC0415

    return MySqlControlRepository()


def _eraser_store() -> Any:
    # pylint: disable=import-outside-toplevel
    from .erasure_mysql import MySqlErasureStore  # noqa: PLC0415

    return MySqlErasureStore(ledger=ledger_from_env())


if __name__ == "__main__":
    sys.exit(main())
