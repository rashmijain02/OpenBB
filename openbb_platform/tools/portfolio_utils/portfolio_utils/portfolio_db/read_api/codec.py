"""Wire encoding of the canonical read API (#1560, FS-019).

* Decimals are exact strings in positional notation (the stored scale is kept;
  no float, no exponent). Non-finite values are refused.
* VSTATE pairs (``value``/``null``/``absent``/``unsupported``) are kept as
  ``<col>`` + ``<col>_state``; only ``value`` ever shows a number, and a
  ``value`` without a number is an integrity error, not a zero.
* An unreported currency is ``XXX`` (ISO "no currency"); never ``USD``.
* Instants are UTC with ``Z``; dates are date-only.
* Cursors are opaque base64url JSON holding only the scope, the pinned
  generation id and the last row's public sort key (no internal row ids).
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from .errors import InvalidCursor

UNREPORTED_CURRENCY = "XXX"
VSTATES = frozenset({"value", "null", "absent", "unsupported"})
CURSOR_VERSION = 1
MAX_CURSOR_LENGTH = 2048


def decimal_text(value: Any) -> str:
    """Return ``value`` (a finite Decimal) as an exact positional string."""
    if not isinstance(value, Decimal):
        raise TypeError("financial values must be Decimal")
    if not value.is_finite():
        raise ValueError("non-finite decimal")
    return format(value, "f")


def vstate(value: Any, state: Any) -> tuple[str | None, str]:
    """Return ``(text or None, state)`` for one VSTATE pair."""
    if state not in VSTATES:
        raise ValueError("unknown value state")
    if state != "value":
        return None, state
    if value is None:
        raise ValueError("value state without a value")
    return decimal_text(value), state


def currency(code: Any) -> str:
    """Return the ISO code, or ``XXX`` when the source reported none."""
    text = str(code or "").strip().upper()
    return text or UNREPORTED_CURRENCY


def instant(value: datetime | None) -> str | None:
    """Return a stored UTC ``DATETIME`` as ISO 8601 with ``Z``."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"


def day(value: date | None) -> str | None:
    """Return a date-only fact as ``YYYY-MM-DD``."""
    return None if value is None else value.isoformat()


def to_utc_naive(value: datetime) -> datetime:
    """Convert a timezone-qualified instant to the stored naive-UTC form."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-qualified")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def encode_cursor(scope: str, generation_id: str | None, after: list[str]) -> str:
    """Encode the continuation point of one page."""
    raw = json.dumps(
        {"v": CURSOR_VERSION, "s": scope, "g": generation_id, "a": after},
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(token: str) -> tuple[str, str | None, list[str]]:
    """Decode a cursor; anything malformed raises :class:`InvalidCursor`."""
    if not token or len(token) > MAX_CURSOR_LENGTH:
        raise InvalidCursor()
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        payload = json.loads(raw)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise InvalidCursor() from None
    if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
        raise InvalidCursor()
    scope, gen, after = payload.get("s"), payload.get("g"), payload.get("a")
    if (
        not isinstance(scope, str)
        or not (gen is None or isinstance(gen, str))
        or not isinstance(after, list)
        or not after
        or not all(isinstance(part, str) for part in after)
    ):
        raise InvalidCursor()
    return scope, gen, after
