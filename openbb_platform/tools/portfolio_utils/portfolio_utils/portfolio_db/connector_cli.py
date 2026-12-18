"""Operator CLI for connector pause, resume and disconnect (#1646, runbook G-3).

Usage (``python -m portfolio_utils.portfolio_db.connector_cli``)::

    connector_cli status     --owner <uuid> [--provider snaptrade]
    connector_cli pause      --owner <uuid> [--reason-file F] [--apply]
    connector_cli resume     --owner <uuid> [--reason-file F] [--apply]
    connector_cli disconnect --owner <uuid> --confirm disconnect
                             [--reason-file F] [--apply]

``--reason-file`` is optional for pause and resume and required for
``disconnect --apply`` (refused ``reason_required`` without it).

Rollback step 1 of the runbook without the import wizard. Every action calls
the same :class:`~.connector_control.ConnectorControl` method as the wizard
route (``pause``, ``resume``, ``disconnect``), so the state checks, the policy
epoch bump, the lifecycle event and therefore the publishers' and the
worker's fences are the wizard's. Nothing here re-implements them.

* **Dry run by default.** Without ``--apply`` the control method runs over a
  :class:`DryRunRepository`: every read is real, every state check and the
  disconnect confirmation run, and the one :class:`PolicyChange` it would commit
  is captured instead of written. The answer shows the planned state and epoch.
  It also checks ``information_schema.COLUMNS`` for the lifecycle ``channel``
  column; when ``migrate_lifecycle_channel`` is missing the answer carries
  ``migration_missing`` and the exit code is 2, so the dry run predicts the
  ``--apply`` failure instead of hiding it.
* **Owner binding.** ``--owner`` must equal ``IMPORT_WIZARD_OWNER_ID``, the
  single owner the wizard binds its sessions to (D1); unset or different is
  refused before any connection. The binding must belong to that owner
  (``ConnectorControl`` refuses otherwise).
* **Authority.** The operator runs this on the host with the
  ``pdp_owner_control`` credentials (``PDP_PORTFOLIO_DB_*``, TLS required, see
  :func:`.._migrate.default_connect`); holding them already is owner authority
  over the control plane (privileges.md, "Operator connector CLI (#1646)").
  Lifecycle events are stamped ``actor = 'owner'``, ``channel = 'operator_cli'``
  and, with ``--reason-file``, the SHA-256 of the reason. The reason text is
  not stored, but an unsalted hash can confirm a guessed reason;
  ``migrate_lifecycle_channel`` must be applied before ``--apply``.
* **Reconnect is not offered.** It needs a new secret-store reference and the
  owner's consent review; it stays a wizard route.
* **Output.** JSON with the fixed :data:`~.connector_control.STATUS_FIELDS`
  (status), or the action, the planned or new state and epochs. Never owner
  ids, binding ids, secret references, account data or the reason text.
  Database errors print the class name and errno only.

Exit codes: 0 ok, 2 refused (nothing written), 1 failure. This is a CLI, not a
route: no HTTP surface, so no MCP profile can reach it.
"""

# CLI: prints are its output (states, epochs and codes; never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ._migrate import MissingSettings
from .connector_control import (
    DISCONNECT_CONFIRMATION,
    LIFECYCLE_TEXT,
    PROVIDERS,
    STATUS_FIELDS,
    ConnectorControl,
    ControlError,
    ControlRepository,
    InMemoryJobQueue,
    PolicyChange,
)

CHANNEL = "operator_cli"
ACTIONS = ("status", "pause", "resume", "disconnect")
# The wizard's owner binding (import_wizard.owner_auth.OWNER_ID_ENV); read here
# directly so this module stays free of web imports.
OWNER_ID_ENV = "IMPORT_WIZARD_OWNER_ID"
REASON_MAX = 500
_REASON_READ_MAX = 4096
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class Refused(Exception):
    """A request refused before anything is written; ``code`` is printable."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DryRunRepository:
    """A :class:`ControlRepository` that reads through and never writes.

    :meth:`commit_change` records the change and returns the epoch it would
    produce (current + 1); every other call goes to the wrapped repository.
    """

    def __init__(self, inner: ControlRepository) -> None:
        self.inner = inner
        self.changes: list[PolicyChange] = []

    def __getattr__(self, name: str) -> Any:
        """Delegate every read to the wrapped repository."""
        return getattr(self.inner, name)

    def commit_change(self, change: PolicyChange) -> int:
        """Capture ``change``; nothing is written."""
        self.changes.append(change)
        return int(self.inner.current_epoch(change.owner_id)) + 1


def configured_owner_id(environ: Mapping[str, str]) -> str:
    """Return the wizard's configured owner id (same rule as ``owner_auth``)."""
    return environ.get(OWNER_ID_ENV, "").strip()[:36]


def check_owner(owner: str, environ: Mapping[str, str]) -> str:
    """Return ``owner`` if it is a UUID and the configured owner; else refuse."""
    if not _UUID.match(owner or ""):
        raise Refused("owner_invalid")
    configured = configured_owner_id(environ)
    if not configured:
        raise Refused("owner_unconfigured")
    if configured != owner:
        raise Refused("owner_mismatch")
    return owner


def reason_digest(path: str | None) -> str | None:
    """Return the SHA-256 of the reason file's normalised UTF-8 text, or ``None``.

    CRLF becomes LF and the text is put in Unicode NFC before stripping, so the
    same reason typed on Windows or macOS hashes the same. The text itself is
    not stored; an unsalted hash can still confirm a guessed reason.
    """
    if path is None:
        return None
    try:
        with Path(path).open("rb") as fh:
            raw = fh.read(_REASON_READ_MAX + 1)
    except OSError as exc:
        raise Refused("reason_unreadable") from exc
    if len(raw) > _REASON_READ_MAX:
        raise Refused("reason_invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refused("reason_invalid") from exc
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n")).strip()
    if not text or len(text) > REASON_MAX:
        raise Refused("reason_invalid")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m portfolio_utils.portfolio_db.connector_cli",
        description=(
            "Connector status, pause, resume and local disconnect without the "
            "import wizard (#1646). Dry run unless --apply. Needs the "
            "PDP_PORTFOLIO_DB_* settings of a pdp_owner_control user and "
            f"{OWNER_ID_ENV}."
        ),
    )
    p.add_argument("action", choices=ACTIONS)
    p.add_argument("--owner", required=True, help="owner id (UUID)")
    p.add_argument("--provider", default="snaptrade", choices=sorted(PROVIDERS))
    p.add_argument(
        "--reason-file",
        help="file with the reason (only its hash is kept); required for "
        "disconnect --apply",
    )
    p.add_argument(
        "--confirm", help=f"disconnect only: the word '{DISCONNECT_CONFIRMATION}'"
    )
    p.add_argument("--apply", action="store_true", help="commit the change")
    return p


def _status(control: ConnectorControl, owner: str, provider: str) -> dict[str, Any]:
    raw = control.status(owner, provider)
    return {k: raw[k] for k in sorted(STATUS_FIELDS)}


def _default_repo() -> ControlRepository:
    # pylint: disable=import-outside-toplevel
    from .connector_control_mysql import MySqlControlRepository  # noqa: PLC0415

    return MySqlControlRepository()


def _channel_migrated(repo: ControlRepository) -> bool:
    """Whether the ``channel`` column exists (``information_schema.COLUMNS``).

    Repositories without a schema (the in-memory one) have no migration to miss.
    """
    probe = getattr(repo, "lifecycle_channel_present", None)
    return True if probe is None else bool(probe())


def _db_error(exc: BaseException) -> dict[str, Any]:
    """Class name and errno only: server messages can carry values."""
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    body: dict[str, Any] = {"error": type(exc).__name__, "errno": code}
    if code == 1054:  # unknown column: the channel migration is missing
        body["hint"] = "apply migrate_lifecycle_channel"
    return body


def _act(
    args: argparse.Namespace,
    repo: ControlRepository,
    digest: str | None,
) -> dict[str, Any]:
    owner, provider = args.owner, args.provider
    target: ControlRepository = repo if args.apply else DryRunRepository(repo)
    control = ConnectorControl(
        target, InMemoryJobQueue(), channel=CHANNEL, reason_sha256=digest
    )
    before = _status(control, owner, provider)
    if args.action == "pause":
        epoch = control.pause(owner, provider)
    elif args.action == "resume":
        epoch = control.resume(owner, provider)
    else:
        epoch = control.disconnect(owner, provider, args.confirm)
    body: dict[str, Any] = {
        "action": args.action,
        "provider": provider,
        "dry_run": not args.apply,
        "channel": CHANNEL,
        "reason_recorded": digest is not None,
        "from_state": before["connection_state"],
        "from_policy_epoch": before["policy_epoch"],
    }
    if args.apply:
        after = _status(control, owner, provider)
        body.update(
            to_state=after["connection_state"],
            policy_epoch=epoch,
            status=after,
        )
    else:
        planned = target.changes[-1]  # type: ignore[attr-defined]
        body.update(
            to_state=planned.binding_state,
            policy_epoch=epoch,
            message="dry run: nothing written (add --apply)",
        )
    if args.action == "disconnect":
        body.update(
            upstream_revoked=False,
            vendor_data_erased=False,
            notice=LIFECYCLE_TEXT["local_disconnect"]["effect"],
        )
    return body


def main(
    argv: Sequence[str] | None = None,
    *,
    repo: ControlRepository | None = None,
    environ: Mapping[str, str] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """CLI entry point: 0 ok, 2 refused, 1 failure. Prints one JSON object.

    ``repo`` and ``environ`` are injectable for tests; by default the
    ``openbb_portfolio`` control repository (``PDP_PORTFOLIO_DB_*``) and
    ``os.environ``.
    """
    args = _parser().parse_args(argv)
    env = os.environ if environ is None else environ
    try:
        check_owner(args.owner, env)
        if args.action == "status" and (
            args.apply or args.reason_file or args.confirm is not None
        ):
            raise Refused("status_takes_no_change_flags")
        if args.action != "disconnect" and args.confirm is not None:
            raise Refused("confirm_is_for_disconnect")
        if args.action == "disconnect" and args.apply and args.reason_file is None:
            raise Refused("reason_required")
        digest = reason_digest(args.reason_file)
    except Refused as exc:
        out(json.dumps({"refused": exc.code}))
        return 2
    try:
        store = repo if repo is not None else _default_repo()
        if args.action == "status":
            control = ConnectorControl(store, InMemoryJobQueue())
            body = _status(control, args.owner, args.provider)
        else:
            body = _act(args, store, digest)
            if not args.apply and not _channel_migrated(store):
                body["migration_missing"] = "apply migrate_lifecycle_channel"
                out(json.dumps(body, sort_keys=True, default=str))
                return 2
    except MissingSettings as exc:  # names the missing env settings, no values
        out(json.dumps({"error": "missing_settings", "detail": str(exc)}))
        return 1
    except ControlError as exc:
        # fixed messages (state names, "connector is not configured"), no values
        out(json.dumps({"refused": str(exc), "kind": exc.kind}))
        return 2
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        out(json.dumps(_db_error(exc)))
        return 1
    out(json.dumps(body, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
