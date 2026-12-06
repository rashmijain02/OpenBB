"""Unit tests for openbb_sec.utils.sec_http (#99 T1).

All offline — `requests_mock` is the HTTP fake. Tests cover:
- L2 User-Agent enforcement (missing config → fast hard error)
- L2 resolution ladder: env → user_settings → raise
- Retry-After honoring (L3)
- gzip negotiation (L3)
- Session reuse (L3)
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from openbb_sec.utils.sec_http import (
    SecHttpConfigError,
    _resolve_user_agent,
    get,
    post,
)

# ---------------------------------------------------------------------------
# L2: _resolve_user_agent — env → user_settings → raise
# ---------------------------------------------------------------------------


def test_resolve_user_agent_uses_env_when_set(monkeypatch):
    """Env SEC_USER_AGENT is the first-resort source."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME Research alice@example.com")
    assert _resolve_user_agent() == "ACME Research alice@example.com"


def test_resolve_user_agent_falls_back_to_user_settings(monkeypatch):
    """No env → consults user_settings.credentials.sec_user_agent."""
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    fake_creds = MagicMock(sec_user_agent="BetaCorp ops@beta.com")
    with patch(
        "openbb_sec.utils.sec_http._user_service_credentials", return_value=fake_creds
    ):
        assert _resolve_user_agent() == "BetaCorp ops@beta.com"


def test_resolve_user_agent_raises_when_nothing_configured(monkeypatch):
    """L2 hard rule: missing UA → SecHttpConfigError, not a silent default."""
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with patch(
        "openbb_sec.utils.sec_http._user_service_credentials", return_value=None
    ), pytest.raises(SecHttpConfigError, match="sec_user_agent"):
        _resolve_user_agent()


def test_resolve_user_agent_raises_when_user_settings_field_missing(monkeypatch):
    """user_settings exists but lacks sec_user_agent → still raises (not silent fallback)."""
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    fake_creds = MagicMock(spec=[])  # No sec_user_agent attribute
    with patch(
        "openbb_sec.utils.sec_http._user_service_credentials", return_value=fake_creds
    ), pytest.raises(SecHttpConfigError):
        _resolve_user_agent()


def test_resolve_user_agent_env_wins_over_user_settings(monkeypatch):
    """Env beats user_settings (operator override)."""
    monkeypatch.setenv("SEC_USER_AGENT", "from-env you@env.com")
    fake_creds = MagicMock(sec_user_agent="from-settings them@settings.com")
    with patch(
        "openbb_sec.utils.sec_http._user_service_credentials", return_value=fake_creds
    ):
        assert _resolve_user_agent() == "from-env you@env.com"


# ---------------------------------------------------------------------------
# L2: get() / post() set the User-Agent header
# ---------------------------------------------------------------------------


def _fake_session_returning(
    status_code: int = 200,
    headers: dict | None = None,
    text: str = "ok",
    json_payload: Any = None,
):
    """Build a MagicMock session whose .request() returns one response.

    Captures the args/kwargs passed to .request() for assertions.
    """
    response = MagicMock(status_code=status_code, headers=headers or {}, text=text)
    if json_payload is not None:
        response.json.return_value = json_payload
    response.raise_for_status.return_value = None
    session = MagicMock()
    session.request.return_value = response
    return session, response


def test_get_sets_user_agent_header_from_env(monkeypatch):
    """Every get() call carries the L2 UA header."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")
    session, _ = _fake_session_returning()
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        get("https://www.sec.gov/test")
    headers = session.request.call_args.kwargs["headers"]
    assert headers["User-Agent"] == "ACME alice@example.com"


def test_post_sets_user_agent_header_from_env(monkeypatch):
    """Every post() call carries the L2 UA header."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")
    session, _ = _fake_session_returning(json_payload={"ok": True})
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        post("https://www.sec.gov/api", json={"q": "x"})
    headers = session.request.call_args.kwargs["headers"]
    assert headers["User-Agent"] == "ACME alice@example.com"


def test_get_negotiates_gzip(monkeypatch):
    """L3: Accept-Encoding: gzip on every request."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")
    session, _ = _fake_session_returning()
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        get("https://www.sec.gov/test")
    headers = session.request.call_args.kwargs["headers"]
    assert "gzip" in headers.get("Accept-Encoding", "")


def test_get_raises_when_no_user_agent_configured(monkeypatch):
    """L2 hard fail — get() raises at first call, never silently makes the request."""
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with patch(
        "openbb_sec.utils.sec_http._user_service_credentials", return_value=None
    ), pytest.raises(SecHttpConfigError):
        get("https://www.sec.gov/test")


# ---------------------------------------------------------------------------
# L3: Retry-After honoring on 429
# ---------------------------------------------------------------------------


def test_get_honors_retry_after_on_429(monkeypatch):
    """L3: 429 with Retry-After header → sleep then retry."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")
    sleeps: list[float] = []
    monkeypatch.setattr("openbb_sec.utils.sec_http.time.sleep", sleeps.append)

    too_many = MagicMock(
        status_code=429, headers={"Retry-After": "1"}, text="throttled"
    )
    too_many.raise_for_status.return_value = None
    ok = MagicMock(status_code=200, headers={}, text="ok")
    ok.raise_for_status.return_value = None

    session = MagicMock()
    session.request.side_effect = [too_many, ok]
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        r = get("https://www.sec.gov/test")
    assert r.status_code == 200
    assert 1 in sleeps  # 1-second Retry-After honored


def test_get_falls_back_to_exponential_backoff_when_no_retry_after_header(monkeypatch):
    """L3: 429 without Retry-After header → exponential fallback."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")
    sleeps: list[float] = []
    monkeypatch.setattr("openbb_sec.utils.sec_http.time.sleep", sleeps.append)

    too_many = MagicMock(status_code=429, headers={}, text="throttled")
    too_many.raise_for_status.return_value = None
    ok = MagicMock(status_code=200, headers={}, text="ok")
    ok.raise_for_status.return_value = None

    session = MagicMock()
    session.request.side_effect = [too_many, ok]
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        r = get("https://www.sec.gov/test")
    assert r.status_code == 200
    assert sleeps and sleeps[0] > 0


def test_get_raises_after_retry_budget_exhausted(monkeypatch):
    """L3: persistent 429 → raises after max_retries."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")
    monkeypatch.setattr("openbb_sec.utils.sec_http.time.sleep", lambda _s: None)

    too_many = MagicMock(
        status_code=429,
        headers={"Retry-After": "1"},
        text="still throttled",
    )
    too_many.raise_for_status.side_effect = requests.HTTPError("429")

    session = MagicMock()
    session.request.return_value = too_many
    with patch(
        "openbb_sec.utils.sec_http._get_session", return_value=session
    ), pytest.raises(requests.HTTPError):
        get("https://www.sec.gov/test", max_retries=2)


# ---------------------------------------------------------------------------
# L3: Session reuse
# ---------------------------------------------------------------------------


def test_get_reuses_module_level_session(monkeypatch):
    """L3: multiple get() calls share one requests.Session for connection pooling."""
    monkeypatch.setenv("SEC_USER_AGENT", "ACME alice@example.com")

    # Reset the global so the test is order-independent.
    from openbb_sec.utils import sec_http as mod

    mod._SESSION = None
    response = MagicMock(status_code=200, headers={}, text="x")
    response.raise_for_status.return_value = None

    # Patch session() creation to a MagicMock factory that records calls.
    real_session_class = MagicMock(
        side_effect=lambda: MagicMock(
            request=MagicMock(return_value=response),
        )
    )
    monkeypatch.setattr(
        "openbb_sec.utils.sec_http.requests.Session", real_session_class
    )

    get("https://www.sec.gov/a")
    sess_a = mod._SESSION
    get("https://www.sec.gov/b")
    assert mod._SESSION is sess_a
    # requests.Session was called exactly once across the two get() calls
    assert real_session_class.call_count == 1


# ---------------------------------------------------------------------------
# Proactive rate limit (#13): SEC fair access is <= 10 requests/second
# ---------------------------------------------------------------------------


class _FakeClock:
    """Monotonic clock that only advances when the code sleeps."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.sleeps.append(secs)
        self.now += secs


@pytest.fixture
def fake_clock(monkeypatch):
    """Fake monotonic clock + sleep, fresh pacing state and a placeholder UA."""
    import openbb_sec.utils.sec_http as mod

    clock = _FakeClock()
    monkeypatch.setattr(mod.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(mod.time, "sleep", clock.sleep)
    monkeypatch.setattr(mod, "_LAST_REQUEST_AT", None)
    monkeypatch.setenv("SEC_USER_AGENT", "ACME ops@example.com")
    return clock


def test_back_to_back_requests_are_spaced_by_min_interval(fake_clock, monkeypatch):
    """Back to back requests are spaced by min interval."""
    monkeypatch.setenv("SEC_MAX_REQUESTS_PER_SECOND", "5")
    session, _ = _fake_session_returning()
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        get("https://www.sec.gov/a")
        get("https://www.sec.gov/b")
        get("https://www.sec.gov/c")
    assert session.request.call_count == 3
    assert fake_clock.sleeps == pytest.approx([0.2, 0.2])


def test_first_request_and_already_elapsed_gap_do_not_sleep(fake_clock, monkeypatch):
    """First request and already elapsed gap do not sleep."""
    monkeypatch.setenv("SEC_MAX_REQUESTS_PER_SECOND", "5")
    session, _ = _fake_session_returning()
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        get("https://www.sec.gov/a")
        fake_clock.now += 0.5
        get("https://www.sec.gov/b")
    assert fake_clock.sleeps == []


def test_rate_above_sec_fair_access_limit_is_clamped_to_ten(fake_clock, monkeypatch):
    """Rate above sec fair access limit is clamped to ten."""
    monkeypatch.setenv("SEC_MAX_REQUESTS_PER_SECOND", "50")
    session, _ = _fake_session_returning()
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        get("https://www.sec.gov/a")
        get("https://www.sec.gov/b")
    assert fake_clock.sleeps == pytest.approx([0.1])


@pytest.mark.parametrize("raw", ["", "abc", "0", "-3"])
def test_invalid_rate_falls_back_to_default(fake_clock, monkeypatch, raw):
    """Invalid rate falls back to default."""
    import openbb_sec.utils.sec_http as mod

    monkeypatch.setenv("SEC_MAX_REQUESTS_PER_SECOND", raw)
    session, _ = _fake_session_returning()
    with patch("openbb_sec.utils.sec_http._get_session", return_value=session):
        get("https://www.sec.gov/a")
        get("https://www.sec.gov/b")
    assert fake_clock.sleeps == pytest.approx(
        [1.0 / mod.DEFAULT_MAX_REQUESTS_PER_SECOND]
    )


def test_default_rate_stays_below_sec_limit():
    """Default rate stays below sec limit."""
    import openbb_sec.utils.sec_http as mod

    assert 0 < mod.DEFAULT_MAX_REQUESTS_PER_SECOND < mod.SEC_MAX_REQUESTS_PER_SECOND_CAP
    assert mod.SEC_MAX_REQUESTS_PER_SECOND_CAP == 10


def test_missing_user_agent_fails_before_throttling(fake_clock, monkeypatch):
    """Missing user agent fails before throttling."""
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setattr(
        "openbb_sec.utils.sec_http._user_service_credentials", lambda: None
    )
    session, _ = _fake_session_returning()
    with patch(
        "openbb_sec.utils.sec_http._get_session", return_value=session
    ), pytest.raises(SecHttpConfigError):
        get("https://www.sec.gov/a")
    assert session.request.call_count == 0
    assert fake_clock.sleeps == []
