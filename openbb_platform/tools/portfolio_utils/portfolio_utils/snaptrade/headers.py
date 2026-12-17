"""Tolerant parsing of SnapTrade rate-limit response headers (FS-008, #1548).

Header values come from the network, so nothing here may raise: anything that
cannot be parsed is reported as ``None`` (absent or unknown).
"""

from __future__ import annotations

import math
from datetime import timezone
from email.utils import parsedate_to_datetime

__all__ = ["MAX_RETRY_AFTER_SECONDS", "non_negative_int", "parse_retry_after"]

MAX_RETRY_AFTER_SECONDS = 120
_MAX_HEADER_DIGITS = 12


def non_negative_int(value: object) -> int | None:
    """Return ``value`` as a non-negative ASCII-decimal int, else ``None``."""
    text = str(value).strip() if value is not None else ""
    if not (text.isascii() and text.isdecimal()) or len(text) > _MAX_HEADER_DIGITS:
        return None
    return int(text)


def parse_retry_after(value: object, now: float) -> int | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date) into seconds.

    An HTTP-date is converted relative to ``now`` (Unix seconds), a past date
    is 0 and a far-future date is clamped to :data:`MAX_RETRY_AFTER_SECONDS`.
    Garbage returns ``None`` so the caller falls back to its own backoff.
    """
    seconds = non_negative_int(value)
    if seconds is not None:
        return seconds
    text = str(value).strip() if value is not None else ""
    if not text or not text.isascii():
        return None
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        delta = math.ceil(moment.timestamp() - float(now))
    except (OverflowError, OSError, ValueError):
        return None
    return min(max(delta, 0), MAX_RETRY_AFTER_SECONDS)
