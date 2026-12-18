"""HTTP layer of the canonical read API (#1560): /api/v1/portfolio.

Token gate, envelope on every status, no existence leak, retryable 503 on DB
outage, no-store headers, private/no-model label, no live/refresh bypass.
"""

# ruff: noqa: D103, S105, S106
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.portfolio_db.read_api.router import (
    API_PREFIX,
    OWNER_ENV,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    create_app,
)
from portfolio_utils.portfolio_db.read_api.service import ReadService

from .read_api_fakes import (
    ACCOUNT,
    NOW,
    OTHER_ACCOUNT,
    OWNER,
    UNKNOWN_ACCOUNT,
    FakeRepository,
    seeded_store,
)

TOKEN = "synthetic-test-token-0001"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = f"{API_PREFIX}/portfolio"


@pytest.fixture
def store():
    return seeded_store()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, OWNER)
    svc = ReadService(FakeRepository(store), clock=lambda: NOW)
    with TestClient(create_app(service=svc)) as c:
        yield c


def test_prefix_is_api_v1():
    assert API_PREFIX == "/api/v1"


def test_positions_envelope_over_http(client):
    res = client.get(f"{BASE}/accounts/{ACCOUNT}/positions", headers=AUTH)
    assert res.status_code == 200
    body = res.json()
    assert body["cache_state"] == "hit"
    assert body["data"][0]["units"] == "10.500000000000"
    assert body["privacy_classification"] == "private_no_model"
    assert "no-store" in res.headers["cache-control"]


def test_token_gate(client, monkeypatch):
    assert client.get(f"{BASE}/accounts").status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert client.get(f"{BASE}/accounts", headers=bad).status_code == 401
    monkeypatch.delenv(TOKEN_ENV)
    res = client.get(f"{BASE}/accounts", headers=AUTH)
    assert res.status_code == 503
    assert res.json()["errors"][0]["code"] == "not_configured"


def test_token_file_wins(client, monkeypatch, tmp_path):
    path = tmp_path / "token"
    path.write_text("file-token-0002\n", encoding="utf-8")
    monkeypatch.setenv(TOKEN_FILE_ENV, str(path))
    assert client.get(f"{BASE}/accounts", headers=AUTH).status_code == 401
    ok = {"Authorization": "Bearer file-token-0002"}
    assert client.get(f"{BASE}/accounts", headers=ok).status_code == 200


def test_owner_must_be_configured(client, monkeypatch):
    monkeypatch.delenv(OWNER_ENV)
    res = client.get(f"{BASE}/accounts", headers=AUTH)
    assert res.status_code == 503


@pytest.mark.parametrize(
    "path",
    [
        f"{BASE}/accounts/{OTHER_ACCOUNT}",
        f"{BASE}/accounts/{UNKNOWN_ACCOUNT}",
        f"{BASE}/accounts/{OTHER_ACCOUNT}/positions",
        f"{BASE}/accounts/{UNKNOWN_ACCOUNT}/positions",
        f"{BASE}/accounts/zzz/positions",
        f"{BASE}/accounts/{ACCOUNT}/secrets",
    ],
)
def test_not_found_never_reveals_existence(client, path):
    res = client.get(path, headers=AUTH)
    assert res.status_code == 404
    body = res.json()
    assert body["errors"] == [
        {"code": "not_found", "message": "not found", "retryable": False}
    ]
    assert body["data"] is None
    assert OTHER_ACCOUNT not in res.text


def test_db_outage_is_retryable_503_envelope(client, store):
    store.down = True
    res = client.get(f"{BASE}/accounts/{ACCOUNT}/positions", headers=AUTH)
    assert res.status_code == 503
    assert res.headers.get("retry-after")
    body = res.json()
    assert body["cache_state"] == "unavailable"
    assert body["data"] is None
    assert body["errors"][0]["retryable"] is True


def test_generation_switch_is_409(client, store):
    from .read_api_fakes import generation  # pylint: disable=import-outside-toplevel

    first = client.get(
        f"{BASE}/accounts/{ACCOUNT}/positions", params={"limit": 1}, headers=AUTH
    ).json()
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(2)
    res = client.get(
        f"{BASE}/accounts/{ACCOUNT}/positions",
        params={"limit": 1, "cursor": first["pagination"]["next_cursor"]},
        headers=AUTH,
    )
    assert res.status_code == 409
    assert res.json()["errors"][0]["code"] == "generation_changed"


@pytest.mark.parametrize("flag", ["live", "refresh", "provider"])
def test_no_upstream_bypass_flag(client, store, flag):
    res = client.get(
        f"{BASE}/accounts/{ACCOUNT}/positions", params={flag: "true"}, headers=AUTH
    )
    assert res.status_code == 400
    assert "positions" not in store.calls


def test_bad_query_values_get_envelope_400(client):
    for params in ({"limit": "abc"}, {"as_of": "2026-12-01T00:00:00"}):
        res = client.get(
            f"{BASE}/accounts/{ACCOUNT}/positions", params=params, headers=AUTH
        )
        assert res.status_code == 400, params
        assert res.json()["errors"][0]["code"] == "invalid_request"


def test_as_of_with_timezone_is_accepted(client):
    res = client.get(
        f"{BASE}/accounts/{ACCOUNT}/positions",
        params={"as_of": "2026-12-17T09:00:00Z"},
        headers=AUTH,
    )
    assert res.status_code == 200
    assert res.json()["cache_state"] == "miss"  # the fake has no history


def test_only_get_is_routed(client):
    res = client.post(f"{BASE}/accounts/{ACCOUNT}/positions", headers=AUTH)
    assert res.status_code == 405


def test_no_docs_or_openapi_exposed(client):
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert client.get(path).status_code == 404


def test_as_of_at_date_limit_is_enveloped_400(client):
    res = client.get(
        f"{BASE}/accounts/{ACCOUNT}/positions",
        params={"as_of": "0001-01-01T00:00:00+05:00"},
        headers=AUTH,
    )
    assert res.status_code == 400
    assert res.json()["errors"][0]["code"] == "invalid_request"


def test_unexpected_error_is_enveloped_500_without_details(client, caplog):
    def boom(*_a, **_k):
        raise KeyError("CANARY-987654.321")

    from .read_api_fakes import FakeSession  # pylint: disable=import-outside-toplevel

    original = FakeSession.accounts
    FakeSession.accounts = boom
    try:
        res = client.get(f"{BASE}/accounts", headers=AUTH)
    finally:
        FakeSession.accounts = original
    assert res.status_code == 500
    body = res.json()
    assert body["errors"][0]["code"] == "internal"
    assert body["privacy_classification"] == "private_no_model"
    assert "no-store" in res.headers["cache-control"]
    assert "CANARY" not in res.text and "CANARY" not in caplog.text
    assert "KeyError" in caplog.text


def test_as_known_at_is_threaded_and_validated(client, store):
    """#1684: the router passes as_known_at; naive or snapshot use is a 400."""
    url = f"{BASE}/accounts/{ACCOUNT}/activities"
    res = client.get(url, headers=AUTH, params={"as_known_at": "2026-12-01T00:00:00"})
    assert res.status_code == 400
    assert "as_known_at" in res.json()["errors"][0]["message"]
    res = client.get(
        f"{BASE}/accounts/{ACCOUNT}/positions",
        headers=AUTH,
        params={"as_known_at": "2026-12-01T00:00:00Z"},
    )
    assert res.status_code == 400
    assert "activities only" in res.json()["errors"][0]["message"]
    res = client.get(url, headers=AUTH, params={"as_known_at": "2026-12-01T00:00:00Z"})
    assert res.status_code == 200
    assert res.json()["meta"]["as_known_at"] == "2026-12-01T00:00:00Z"
    assert res.json()["cache_state"] == "miss"
