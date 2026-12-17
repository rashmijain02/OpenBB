"""Bounded retry/backoff for SnapTrade reads (FS-008, #1548, PRD 16).

:class:`ResilientReader` wraps a :class:`SnapTradeReadClient` and is the only
entry point worker jobs should use for reads:

* Only idempotent ``GET`` reads are retried, and only on 429, 5xx and
  transport failures/timeouts. Redirects, 4xx (including 401 and 403),
  decode errors and every ``OperationDenied`` (allowlist, cost guard,
  capability, rate limiter) stop at once. Non-GET operations (the
  owner-triggered portal session) are sent at most once.
* 401 is never retried. The FS-007 client deliberately discards error
  bodies, so a clock-skew 401 cannot be told apart from a credential
  failure; both need owner action (PRD 16: auth failures stop).
* Exponential backoff ``base_delay * 2**(n-1)`` capped at ``max_delay``,
  with jitter that only ever shortens a delay, and never less than the
  ``Retry-After`` (seconds or HTTP-date) / rate-limit reset the server asked for.
* Three attempts by default (PRD 16), at most five, and a total time budget
  per read. A wait the budget or ``max_rate_limit_wait`` cannot cover aborts
  with :class:`RetryExhausted` instead of hammering.

Clock, sleep and jitter source are injected so tests never block. Logs carry
the operation id, attempt number, error category and delay only.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .client import ReadResult, SnapTradeReadClient
from .cost_guard import CostGuard
from .credentials import PersonalApiKey
from .errors import (
    RedirectRefused,
    SnapTradeAdapterError,
    SnapTradeHTTPError,
    TransportError,
)
from .operations import get_operation
from .ratelimit import RateLimitState, RateLimitTracker
from .transport import Transport

logger = logging.getLogger("portfolio_utils.snaptrade")

__all__ = [
    "ReadAttempt",
    "ResilientReader",
    "RetryExhausted",
    "RetryPolicy",
    "build_reader",
]

_MAX_ATTEMPTS_CAP = 5


class RetryExhausted(SnapTradeAdapterError):
    """The read was given up. Carries counts and categories only."""

    category = "retry_exhausted"

    def __init__(
        self,
        reason: str,
        attempts: int,
        last_category: str | None = None,
        last_status: int | None = None,
    ) -> None:
        self.reason = reason
        self.attempts = attempts
        self.last_category = last_category
        self.last_status = last_status
        super().__init__(
            f"snaptrade read gave up reason={reason} attempts={attempts} "
            f"last={last_category}"
        )

    def __repr__(self) -> str:
        """Return a repr with reason, counts and category only."""
        return (
            f"RetryExhausted(reason={self.reason!r}, attempts={self.attempts}, "
            f"last_category={self.last_category!r})"
        )


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry settings. Seconds throughout."""

    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 60.0
    jitter: float = 0.5
    total_budget: float = 300.0
    max_rate_limit_wait: float = 120.0

    def __post_init__(self) -> None:
        """Reject unbounded or nonsensical settings."""
        if isinstance(self.max_attempts, bool) or not (
            isinstance(self.max_attempts, int)
            and 1 <= self.max_attempts <= _MAX_ATTEMPTS_CAP
        ):
            raise ValueError("max_attempts must be between 1 and 5")
        if not 0 <= self.base_delay <= self.max_delay:
            raise ValueError("need 0 <= base_delay <= max_delay")
        if not 0 <= self.jitter <= 1:
            raise ValueError("jitter must be within [0, 1]")
        if not self.total_budget > 0:
            raise ValueError("total_budget must be positive")
        if not self.max_rate_limit_wait >= 0:
            raise ValueError("max_rate_limit_wait must be non-negative")

    def backoff(self, attempt: int, rng: Callable[[], float]) -> float:
        """Return the jittered delay after failed attempt number ``attempt``."""
        delay = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        sample = min(max(float(rng()), 0.0), 1.0)
        return delay * (1.0 - self.jitter * sample)


@dataclass(frozen=True)
class ReadAttempt:
    """A successful read plus how many attempts it took."""

    result: ReadResult
    attempts: int


def _retryable(exc: SnapTradeAdapterError) -> bool:
    if isinstance(exc, SnapTradeHTTPError):
        return exc.status == 429 or exc.status >= 500
    return isinstance(exc, TransportError) and not isinstance(exc, RedirectRefused)


class ResilientReader:
    """Retry, rate-limit and budget wrapper around the read client."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        client: SnapTradeReadClient,
        *,
        tracker: RateLimitTracker,
        policy: RetryPolicy | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        rng: Callable[[], float] | None = None,
    ) -> None:
        """Wire the reader; the tracker should also be one of the client guards."""
        self._client = client
        self._tracker = tracker
        self._policy = policy or RetryPolicy()
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._rng = rng or random.random  # noqa: S311  (jitter, not crypto)

    def __repr__(self) -> str:
        """Return a repr without credentials or payloads."""
        return f"ResilientReader(max_attempts={self._policy.max_attempts})"

    __str__ = __repr__

    @property
    def rate_limit(self) -> RateLimitState:
        """Return the current rate-limit snapshot."""
        return self._tracker.state

    def now(self) -> float:
        """Return the injected wall-clock time (Unix seconds)."""
        return float(self._clock())

    def read(
        self,
        op_id: str,
        path_params: Mapping[str, Any] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> ReadAttempt:
        """Run one allowlisted read with bounded retries."""
        retry_ok = get_operation(op_id).method == "GET"
        policy = self._policy
        start = self.now()
        attempt = 0
        pending = self._tracker.wait_needed()
        while True:
            self._wait(op_id, pending, start, attempt, None)
            attempt += 1
            failure: SnapTradeAdapterError | None = None
            try:
                result = self._client.call(op_id, path_params, query)
            except SnapTradeAdapterError as exc:
                if not (retry_ok and _retryable(exc)):
                    raise
                failure = exc
            else:
                self._tracker.observe_headers(result.rate_limit)
                return ReadAttempt(result, attempt)
            status = getattr(failure, "status", None)
            if isinstance(failure, SnapTradeHTTPError):
                self._tracker.observe_retry_after(failure.retry_after)
            if attempt >= policy.max_attempts:
                logger.warning(
                    "snaptrade retry exhausted op=%s attempts=%d category=%s",
                    op_id,
                    attempt,
                    failure.category,
                )
                raise RetryExhausted(
                    "attempts", attempt, failure.category, status
                ) from None
            pending = max(policy.backoff(attempt, self._rng), 0.0)
            pending = max(pending, self._tracker.wait_needed())
            logger.info(
                "snaptrade retry op=%s attempt=%d category=%s delay=%.1f",
                op_id,
                attempt,
                failure.category,
                pending,
            )
            self._wait(op_id, pending, start, attempt, failure, backoff=True)
            pending = self._tracker.wait_needed()

    def _wait(  # pylint: disable=too-many-arguments
        self,
        op_id: str,
        seconds: float,
        start: float,
        attempt: int,
        failure: SnapTradeAdapterError | None,
        *,
        backoff: bool = False,
    ) -> None:
        if seconds <= 0:
            return
        policy = self._policy
        elapsed = self.now() - start
        rate_wait = self._tracker.wait_needed()
        reason = None
        if rate_wait > policy.max_rate_limit_wait:
            reason = "rate_limit_wait"
        elif elapsed + seconds > policy.total_budget:
            reason = "budget" if backoff and rate_wait <= 0 else "rate_limit_wait"
        if reason is not None:
            category = failure.category if failure is not None else None
            logger.warning(
                "snaptrade read aborted op=%s reason=%s attempts=%d",
                op_id,
                reason,
                attempt,
            )
            raise RetryExhausted(
                reason, attempt, category, getattr(failure, "status", None)
            ) from None
        self._sleep(seconds)


def build_reader(  # pylint: disable=too-many-arguments
    credentials: PersonalApiKey,
    *,
    transport: Transport | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    rng: Callable[[], float] | None = None,
    policy: RetryPolicy | None = None,
    also_block: Iterable[str] = (),
    capabilities: Iterable[str] = (),
    reserve: int = 0,
    timeout: float = 30.0,
) -> ResilientReader:
    """Build the standard worker read stack.

    The client always gets the $0 :class:`CostGuard` first and the
    :class:`RateLimitTracker` second in its ``guards`` hook; there is no way
    to build a reader without the cost guard.
    """
    wall = clock or time.time
    tracker = RateLimitTracker(clock=wall, reserve=reserve)
    client = SnapTradeReadClient(
        credentials,
        transport=transport,
        clock=lambda: int(wall()),
        capabilities=capabilities,
        guards=(CostGuard(also_block=also_block), tracker),
        timeout=timeout,
    )
    return ResilientReader(
        client, tracker=tracker, policy=policy, clock=wall, sleep=sleep, rng=rng
    )
