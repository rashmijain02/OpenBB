"""Owner binding and reason capture shared by the operator CLIs (#1646, #1696).

``connector_cli``, ``publish.pointer_rollback``, ``erasure_ledger`` and
``rebuild_verifier`` refuse unless ``--owner`` equals
``IMPORT_WIZARD_OWNER_ID``, the single owner the import wizard binds its
sessions to (D1). A free-text reason is read from a file and only its SHA-256
is kept, so no reason text reaches audit rows, CLI output or logs. The owner
rollback route hashes its reason the same way (``reason_text_digest``, #1714).

Web-free on purpose: routes may import the modules that import this one, and
nothing here pulls in a web framework or a CLI's ``main``.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path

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
    return reason_text_digest(text)


def reason_text_digest(text: str) -> str:
    """Return the SHA-256 of a reason given as text (normalised as for a file).

    The import wizard's owner rollback route uses this so its stored reason is
    ``sha256:<hex>`` like the operator CLI's, and the same reason gives the
    same hash on both channels (#1714). Refuses ``reason_invalid`` when the
    normalised text is empty or longer than ``REASON_MAX``.
    """
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n")).strip()
    if not text or len(text) > REASON_MAX:
        raise Refused("reason_invalid")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
