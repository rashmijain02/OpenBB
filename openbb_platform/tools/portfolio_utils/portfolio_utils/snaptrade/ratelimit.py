"""Rate-limit tracking for the SnapTrade worker adapter (FS-008, #1548, PRD 16).

:class:`RateLimitTracker` reads the ``X-RateLimit-Limit``,
``X-RateLimit-Remaining``, ``X-RateLimit-Reset`` and ``Retry-After`` headers
that the FS-007 client exposes on :attr:`ReadResult.rate_limit` (and the
``retry_after`` carried by a 429 :class:`SnapTradeHTTPError`). It answers one
question, :meth:`RateLimitTracker.wait_needed`: how long must the worker wait
before the next request so it never hammers an exhausted window?

It is also a client guard: as a callable it vetoes a request (raising
:class:`RateLimitExhausted` before anything is signed) while the window is
exhausted. It never sleeps itself; the retrying reader decides whether to
wait or abort.

``X-RateLimit-Reset`` is read as seconds-until-reset, or as an absolute Unix
time when the value is at least ``1e9``. Malformed or negative values are
ignored, never guessed.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from .errors import OperationDenied
from .operations import PreparedRequest

__all__ = ["RateLimitExhausted", "RateLimitState", "RateLimitTracker"]

_EPOCH_THRESHOLD = 1_000_000_000
_MAX_HEADER_DIGITS = 12


class RateLimitExhausted(OperationDenied):
    """The local tracker refused a request because the window is exhausted."""

    category = "rate_limited_local"


@dataclass(frozen=True)
class RateLimitState:
    """Last observed rate-limit window. Times are Unix seconds."""

    limit: int | None = None
    remaining: int | None = None
    reset_at: float | None = None
    retry_after_until: float | None = None
    observed_at: float | None = None


def _non_negative_int(value: object) -> int | None:
    text = str(value).strip() if value is not None else ""
    if not text.isdigit() or len(text) > _MAX_HEADER_DIGITS:
        return None
    return int(text)


class RateLimitTracker:
    """Track SnapTrade rate-limit headers and say when it is safe to call."""

    def __init__(
        self, *, clock: Callable[[], float] | None = None, reserve: int = 0
    ) -> None:
        """Create a tracker; requests stop while ``remaining <= reserve``."""
        if isinstance(reserve, bool) or not isinstance(reserve, int) or reserve < 0:
            raise ValueError("reserve must be a non-negative integer")
        self._clock = clock or time.time
        self._reserve = reserve
        self._state = RateLimitState()

    def __repr__(self) -> str:
        """Return a repr with the window counters only."""
        s = self._state
        return f"RateLimitTracker(remaining={s.remaining}, limit={s.limit})"

    @property
    def state(self) -> RateLimitState:
        """Return the current (immutable) state snapshot."""
        return self._state

    def observe_headers(self, headers: Mapping[str, str]) -> None:
        """Update the window from response headers (any key case)."""
        now = float(self._clock())
        lowered = {str(k).lower(): v for k, v in dict(headers or {}).items()}
        state = replace(self._state, observed_at=now)
        limit = _non_negative_int(lowered.get("x-ratelimit-limit"))
        remaining = _non_negative_int(lowered.get("x-ratelimit-remaining"))
        reset = _non_negative_int(lowered.get("x-ratelimit-reset"))
        if limit is not None:
            state = replace(state, limit=limit)
        if remaining is not None:
            reset_at = None
            if reset is not None:
                reset_at = float(reset) if reset >= _EPOCH_THRESHOLD else now + reset
            state = replace(state, remaining=remaining, reset_at=reset_at)
        self._state = state
        retry_after = _non_negative_int(lowered.get("retry-after"))
        if retry_after is not None:
            self.observe_retry_after(retry_after)

    def observe_retry_after(self, seconds: int | None) -> None:
        """Record a ``Retry-After`` (seconds) from a 429/503 response."""
        if seconds is None or isinstance(seconds, bool) or seconds < 0:
            return
        until = float(self._clock()) + float(seconds)
        current = self._state.retry_after_until
        if current is None or until > current:
            self._state = replace(self._state, retry_after_until=until)

    def wait_needed(self) -> float:
        """Return seconds to wait before the next call (``inf`` if unknown)."""
        now = float(self._clock())
        s = self._state
        wait = 0.0
        if s.retry_after_until is not None:
            if s.retry_after_until > now:
                wait = s.retry_after_until - now
            else:
                self._state = s = replace(s, retry_after_until=None)
        if s.remaining is not None and s.remaining <= self._reserve:
            if s.reset_at is None:
                return math.inf
            if s.reset_at > now:
                wait = max(wait, s.reset_at - now)
            else:
                # Window rolled over; counters are unknown until next response.
                self._state = replace(s, remaining=None, reset_at=None)
        return wait

    def __call__(self, prepared: PreparedRequest) -> None:
        """Client guard: veto the request while the window is exhausted."""
        del prepared  # the decision does not depend on the request
        if self.wait_needed() > 0:
            raise RateLimitExhausted("snaptrade rate limit window is exhausted")
