"""Owner binding and reason capture shared by the operator CLIs (#1646, #1696).

``connector_cli``, ``publish.pointer_rollback``, ``erasure_ledger`` and
``rebuild_verifier`` refuse unless ``--owner`` equals
``IMPORT_WIZARD_OWNER_ID``, the single owner the import wizard binds its
sessions to (D1). A free-text reason is read from a file and only its SHA-256
is kept, so no reason text reaches audit rows, CLI output or logs. The owner
rollback route hashes its reason the same way (``reason_text_digest``, #1714).
A reason is one line on every channel, and :class:`QuietArgumentParser` keeps
argparse errors from echoing a mistyped reason or secret (#1740).

Web-free on purpose: routes may import the modules that import this one, and
nothing here pulls in a web framework or a CLI's ``main``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import NoReturn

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


def normalise_reason(text: str) -> str:
    """Return the reason as it is hashed: CRLF to LF, Unicode NFC, stripped."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n")).strip()


def reason_text_digest(text: str) -> str:
    """Return the SHA-256 of a reason given as text (normalised as for a file).

    The import wizard's owner rollback route uses this so its stored reason is
    ``sha256:<hex>`` like the operator CLI's, and the same reason gives the
    same hash on both channels (#1714). Refuses ``reason_invalid`` when the
    normalised text is empty, longer than ``REASON_MAX``, or keeps a control
    character other than a tab. One rule for every channel (#1740): the owner
    route already refused line breaks, so a reason file is a single line too
    (surrounding blank lines and the final newline are stripped first).
    """
    text = normalise_reason(text)
    if not text or len(text) > REASON_MAX:
        raise Refused("reason_invalid")
    if any(ord(ch) < 32 and ch != "\t" for ch in text):
        raise Refused("reason_invalid")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


ARGUMENTS_INVALID = "arguments_invalid"


class QuietArgumentParser(argparse.ArgumentParser):
    """``ArgumentParser`` whose errors never echo an argument (#1740).

    argparse's default ``error()`` prints the usage and a message that quotes
    the offending token (``unrecognized arguments: --Reason <text>``, ``invalid
    choice: '<text>'``), so a mistyped reason or secret would reach the
    terminal, shell history captures and CI logs. This parser prints only
    ``{"refused": "arguments_invalid"}`` to stderr and exits 2. Sub-parsers
    created by ``add_subparsers`` inherit the class. ``--help`` is unchanged.
    """

    def error(self, message: str) -> NoReturn:
        """Exit 2 with a fixed code; ``message`` (it may quote input) is dropped."""
        del message
        self.exit(2, json.dumps({"refused": ARGUMENTS_INVALID}) + "\n")
