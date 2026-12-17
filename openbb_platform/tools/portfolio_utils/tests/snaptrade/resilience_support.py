"""Shared helpers for the FS-008 resilience tests (#1548).

A fake wall clock whose ``sleep`` advances time, so retry, backoff and
rate-limit waits are deterministic and never actually block.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from portfolio_utils.snaptrade import PersonalApiKey, TransportResponse
from portfolio_utils.snaptrade.retry import RetryPolicy, build_reader

from .adapter_support import (
    CANARY_CLIENT_ID,
    CANARY_CONSUMER_KEY,
    FROZEN_TS,
    RecordingTransport,
    ok_json,
)
from .isolation import load_fixture

PAGE_FILES = (
    "transactions/transactions_page_1.json",
    "transactions/transactions_page_2.json",
    "transactions/transactions_page_3.json",
)


class FakeClock:
    """Wall clock in epoch seconds; ``sleep`` advances it and is recorded."""

    def __init__(self, start: float = float(FROZEN_TS)) -> None:
        """Start the clock at ``start``."""
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        """Return the current fake time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Record the sleep and advance time; never blocks."""
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += seconds


def status(code: int, **headers: str) -> TransportResponse:
    """Build an error response with a synthetic JSON body."""
    return ok_json({"detail": "SYNTHETIC"}, status=code, **headers)


def fixture_response(relative: str, **headers: str) -> TransportResponse:
    """Wrap a synthetic fixture body as a 200 response."""
    return ok_json(load_fixture(relative), **headers)


def page_responses(files: Sequence[str] = PAGE_FILES) -> list[TransportResponse]:
    """Return 200 responses for the given transaction page fixtures."""
    return [fixture_response(f) for f in files]


def make_reader(
    responses: Sequence[TransportResponse] = (),
    *,
    policy: RetryPolicy | None = None,
    rng_value: float = 0.0,
    transport_cls: type[RecordingTransport] = RecordingTransport,
    **kwargs: Any,
):
    """Return ``(reader, transport, clock)`` wired with fakes only."""
    transport = transport_cls(responses=list(responses))
    clock = FakeClock()
    reader = build_reader(
        PersonalApiKey(client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY),
        transport=transport,
        clock=clock,
        sleep=clock.sleep,
        rng=lambda: rng_value,
        policy=policy or RetryPolicy(),
        **kwargs,
    )
    return reader, transport, clock
