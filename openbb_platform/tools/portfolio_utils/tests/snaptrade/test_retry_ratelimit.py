"""Rate-limit tracking and bounded retry/backoff (FS-008, #1548, PRD 16).

All timing uses an injected fake clock whose ``sleep`` only advances time.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import logging

import pytest
from portfolio_utils.snaptrade import (
    InvalidRequestParameter,
    PreparedRequest,
    ResponseDecodeError,
    SnapTradeHTTPError,
    TransportError,
    TransportResponse,
)
from portfolio_utils.snaptrade.ratelimit import RateLimitExhausted, RateLimitTracker
from portfolio_utils.snaptrade.retry import RetryExhausted, RetryPolicy

from .adapter_support import (
    ACCOUNT_ID,
    AUTH_ID,
    RecordingTransport,
    make_client,
    ok_json,
)
from .isolation import load_manifest
from .resilience_support import FakeClock, make_reader, status

_PREPARED = PreparedRequest("list_accounts", "GET", "/accounts", ())


def _manifest_headers(name: str) -> dict[str, str]:
    entry = next(
        f for f in load_manifest()["fixtures"] if f["file"] == f"errors/{name}.json"
    )
    return dict(entry.get("headers", {}))


# -- rate limit tracker -----------------------------------------------------


def test_tracker_reads_fixture_headers():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    tracker.observe_headers(_manifest_headers("http_429"))
    state = tracker.state
    assert (state.limit, state.remaining) == (250, 0)
    assert state.reset_at == pytest.approx(clock.now + 30)
    assert tracker.wait_needed() == pytest.approx(30)


def test_tracker_free_when_remaining_positive():
    tracker = RateLimitTracker(clock=FakeClock())
    tracker.observe_headers({"X-RateLimit-Remaining": "5", "X-RateLimit-Reset": "60"})
    assert tracker.wait_needed() == 0
    tracker(_PREPARED)  # guard does not veto


def test_tracker_reserve_waits_before_exhaustion():
    tracker = RateLimitTracker(clock=FakeClock(), reserve=2)
    tracker.observe_headers({"x-ratelimit-remaining": "2", "x-ratelimit-reset": "10"})
    assert tracker.wait_needed() == pytest.approx(10)


def test_tracker_window_expires_with_clock():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    tracker.observe_headers({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "30"})
    clock.sleep(30)
    assert tracker.wait_needed() == 0


def test_tracker_absolute_epoch_reset():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    tracker.observe_headers(
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(clock.now) + 45)}
    )
    assert tracker.wait_needed() == pytest.approx(45)


def test_tracker_exhausted_without_reset_is_unbounded():
    tracker = RateLimitTracker(clock=FakeClock())
    tracker.observe_headers({"x-ratelimit-remaining": "0"})
    assert tracker.wait_needed() == float("inf")


def test_tracker_ignores_garbage_headers():
    tracker = RateLimitTracker(clock=FakeClock())
    tracker.observe_headers(
        {"x-ratelimit-remaining": "-3", "x-ratelimit-reset": "soon", "retry-after": "x"}
    )
    assert tracker.wait_needed() == 0
    assert tracker.state.remaining is None


def test_tracker_guard_vetoes_when_exhausted():
    tracker = RateLimitTracker(clock=FakeClock())
    tracker.observe_retry_after(20)
    with pytest.raises(RateLimitExhausted):
        tracker(_PREPARED)


def test_tracker_guard_stops_direct_client_hammering():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    transport = RecordingTransport(
        responses=[
            ok_json([], **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9"})
        ]
    )
    client, _ = make_client(transport, guards=[tracker])
    result = client.list_accounts()
    tracker.observe_headers(result.rate_limit)
    with pytest.raises(RateLimitExhausted):
        client.list_accounts()
    assert len(transport.calls) == 1


# -- retry policy -----------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": 6},
        {"base_delay": -1},
        {"base_delay": 10, "max_delay": 5},
        {"total_budget": 0},
        {"jitter": 1.5},
        {"max_rate_limit_wait": -1},
    ],
)
def test_policy_rejects_unbounded_settings(kwargs):
    with pytest.raises(ValueError):
        RetryPolicy(**kwargs)


def test_default_policy_is_three_attempts():
    assert RetryPolicy().max_attempts == 3


# -- retrying reader --------------------------------------------------------


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_retries_transient_status_then_succeeds(code):
    reader, transport, clock = make_reader([status(code), ok_json([])])
    attempt = reader.read("list_accounts")
    assert attempt.attempts == 2
    assert attempt.result.status == 200
    assert len(transport.calls) == 2
    assert len(clock.sleeps) == 1


def test_exponential_backoff_with_jitter_bounded():
    policy = RetryPolicy(max_attempts=4, base_delay=2.0, max_delay=5.0, jitter=0.5)
    reader, _, clock = make_reader(
        [status(500), status(500), status(500), ok_json([])],
        policy=policy,
        rng_value=1.0,
    )
    reader.read("list_accounts")
    # base*2**n = 2, 4, 8 -> capped at 5; full jitter value 1.0 halves each.
    assert clock.sleeps == pytest.approx([1.0, 2.0, 2.5])


def test_jitter_zero_rng_uses_full_delay():
    reader, _, clock = make_reader(
        [status(503), ok_json([])], policy=RetryPolicy(base_delay=3.0), rng_value=0.0
    )
    reader.read("list_accounts")
    assert clock.sleeps == pytest.approx([3.0])


def test_attempts_are_bounded():
    reader, transport, _ = make_reader([status(500)] * 10)
    with pytest.raises(RetryExhausted) as info:
        reader.read("list_accounts")
    assert len(transport.calls) == 3
    assert info.value.attempts == 3
    assert info.value.reason == "attempts"
    assert info.value.last_status == 500


def test_honors_retry_after_from_fixture_headers():
    headers = _manifest_headers("http_429")
    reader, transport, clock = make_reader(
        [status(429, **headers), ok_json([])], policy=RetryPolicy(base_delay=1.0)
    )
    reader.read("list_accounts")
    assert len(transport.calls) == 2
    assert sum(clock.sleeps) == pytest.approx(30)


def test_retry_after_beyond_limit_aborts_without_hammering():
    reader, transport, _ = make_reader(
        [status(429, **{"Retry-After": "600"}), ok_json([])],
        # Budget large enough that only the wait cap can stop the read.
        policy=RetryPolicy(max_rate_limit_wait=60, total_budget=10_000),
    )
    with pytest.raises(RetryExhausted) as info:
        reader.read("list_accounts")
    assert info.value.reason == "rate_limit_wait"
    assert len(transport.calls) == 1


def test_total_time_budget_stops_retries():
    policy = RetryPolicy(
        max_attempts=5, base_delay=4.0, max_delay=40.0, total_budget=10.0
    )
    reader, transport, clock = make_reader([status(500)] * 5, policy=policy)
    with pytest.raises(RetryExhausted) as info:
        reader.read("list_accounts")
    assert info.value.reason == "budget"
    assert sum(clock.sleeps) <= 10.0
    assert len(transport.calls) < 5


def test_timeouts_are_retried():
    class Flaky(RecordingTransport):
        def send(self, method, url, headers, body, timeout):  # type: ignore[override]
            super().send(method, url, headers, body, timeout)
            if len(self.calls) == 1:
                raise TimeoutError("synthetic timeout")
            return ok_json([])

    reader, transport, _ = make_reader(transport_cls=Flaky)
    assert reader.read("list_accounts").attempts == 2
    assert len(transport.calls) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_client_errors_are_not_retried(code):
    reader, transport, clock = make_reader([status(code), ok_json([])])
    with pytest.raises(SnapTradeHTTPError) as info:
        reader.read("get_balances", {"accountId": ACCOUNT_ID})
    assert info.value.status == code
    assert len(transport.calls) == 1
    assert clock.sleeps == []


def test_clock_skew_401_is_not_retried():
    # The adapter drops error bodies, so a skew 401 is indistinguishable from
    # any other 401; it stops and needs action (PRD 16).
    reader, transport, _ = make_reader([status(401), ok_json({})])
    with pytest.raises(SnapTradeHTTPError):
        reader.read("get_balances", {"accountId": ACCOUNT_ID})
    assert len(transport.calls) == 1


def test_decode_errors_and_denials_are_not_retried():
    reader, transport, _ = make_reader(
        [TransportResponse(200, {}, b"not json"), ok_json([])]
    )
    with pytest.raises(ResponseDecodeError):
        reader.read("list_accounts")
    assert len(transport.calls) == 1
    with pytest.raises(InvalidRequestParameter):
        reader.read("get_balances", {"accountId": "not-a-uuid"})
    assert len(transport.calls) == 1


def test_non_get_operations_are_never_retried():
    reader, transport, _ = make_reader(
        [status(503), ok_json({"redirectURI": "https://example.invalid/x"})],
        capabilities=("portal_session",),
    )
    with pytest.raises(SnapTradeHTTPError):
        reader.read("create_read_only_portal_session")
    assert len(transport.calls) == 1


def test_redirects_are_not_retried():
    reader, transport, _ = make_reader([status(302), ok_json([])])
    with pytest.raises(TransportError):
        reader.read("list_accounts")
    assert len(transport.calls) == 1


def test_preemptive_wait_from_success_headers():
    exhausted = ok_json([], **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "7"})
    reader, transport, clock = make_reader([exhausted, ok_json([])])
    reader.read("list_accounts")
    assert clock.sleeps == []
    reader.read("get_connection", {"authorizationId": AUTH_ID})
    assert clock.sleeps == pytest.approx([7])
    assert len(transport.calls) == 2


def test_preemptive_abort_when_reset_unknown():
    exhausted = ok_json([], **{"X-RateLimit-Remaining": "0"})
    reader, transport, _ = make_reader([exhausted, ok_json([])])
    reader.read("list_accounts")
    with pytest.raises(RetryExhausted) as info:
        reader.read("list_accounts")
    assert info.value.reason == "rate_limit_wait"
    assert len(transport.calls) == 1


def test_retry_logs_carry_no_urls_or_secrets(caplog):
    reader, _, _ = make_reader([status(503), ok_json([])])
    with caplog.at_level(logging.DEBUG, logger="portfolio_utils.snaptrade"):
        reader.read("get_balances", {"accountId": ACCOUNT_ID})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "retry" in text
    assert ACCOUNT_ID not in text
    assert "api.snaptrade.com" not in text
    assert "Signature" not in text


# -- header hardening: non-ASCII digits and HTTP-date Retry-After -----------


def _http_date(clock: FakeClock, offset: float) -> str:
    from email.utils import formatdate

    return formatdate(clock.now + offset, usegmt=True)


@pytest.mark.parametrize("bad", ["²", "٣", "１", "²³"])
def test_tracker_ignores_non_ascii_digit_headers(bad):
    tracker = RateLimitTracker(clock=FakeClock())
    tracker.observe_headers(
        {
            "x-ratelimit-limit": bad,
            "x-ratelimit-remaining": bad,
            "x-ratelimit-reset": bad,
            "retry-after": bad,
        }
    )
    assert tracker.wait_needed() == 0
    assert tracker.state.remaining is None
    assert tracker.state.limit is None


def test_success_with_superscript_headers_does_not_crash():
    reader, _, _ = make_reader(
        [ok_json([], **{"X-RateLimit-Remaining": "²", "Retry-After": "²"})]
    )
    assert reader.read("list_accounts").attempts == 1


def test_429_with_superscript_retry_after_falls_back_to_backoff():
    reader, transport, clock = make_reader(
        [status(429, **{"Retry-After": "²"}), ok_json([])],
        policy=RetryPolicy(base_delay=1.0),
    )
    reader.read("list_accounts")
    assert len(transport.calls) == 2
    assert sum(clock.sleeps) == pytest.approx(1.0)


def test_tracker_reads_http_date_retry_after():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    tracker.observe_headers({"retry-after": _http_date(clock, 30)})
    assert tracker.wait_needed() == pytest.approx(30, abs=1)


def test_tracker_past_http_date_means_zero():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    tracker.observe_headers({"retry-after": _http_date(clock, -3600)})
    assert tracker.wait_needed() == 0


def test_tracker_far_future_http_date_is_clamped():
    clock = FakeClock()
    tracker = RateLimitTracker(clock=clock)
    tracker.observe_headers({"retry-after": _http_date(clock, 10**7)})
    assert tracker.wait_needed() == pytest.approx(120, abs=1)


@pytest.mark.parametrize("junk", ["soon", "Wed, 99 Foo 2026", "1e3", "-5", ""])
def test_tracker_garbage_retry_after_is_unknown(junk):
    tracker = RateLimitTracker(clock=FakeClock())
    tracker.observe_headers({"retry-after": junk})
    assert tracker.wait_needed() == 0


def test_429_http_date_retry_after_is_honored():
    reader, transport, clock = make_reader(
        [ok_json([])], policy=RetryPolicy(base_delay=1.0)
    )
    transport.responses = [
        status(429, **{"Retry-After": _http_date(clock, 30)}),
        ok_json([]),
    ]
    reader.read("list_accounts")
    assert len(transport.calls) == 2
    assert sum(clock.sleeps) == pytest.approx(30, abs=1)


def test_429_past_http_date_uses_backoff():
    reader, transport, clock = make_reader(
        [ok_json([])], policy=RetryPolicy(base_delay=1.0)
    )
    transport.responses = [
        status(429, **{"Retry-After": _http_date(clock, -600)}),
        ok_json([]),
    ]
    reader.read("list_accounts")
    assert len(transport.calls) == 2
    assert sum(clock.sleeps) == pytest.approx(1.0)


def test_429_far_future_http_date_clamped_and_budget_enforced():
    reader, transport, clock = make_reader(
        [ok_json([])], policy=RetryPolicy(total_budget=60, max_rate_limit_wait=300)
    )
    transport.responses = [
        status(429, **{"Retry-After": _http_date(clock, 10**7)}),
        ok_json([]),
    ]
    with pytest.raises(RetryExhausted):
        reader.read("list_accounts")
    assert len(transport.calls) == 1
