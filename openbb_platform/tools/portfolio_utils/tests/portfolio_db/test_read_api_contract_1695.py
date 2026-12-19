"""Read API wire contract (#1695): canonical and mirror read routes.

The error object, status codes and instant format of ``/api/v1/portfolio``
and ``/api/v1/broker-cache`` are the ones every PDP surface now shares
(``portfolio_db.wire_contract``). Synthetic in-memory data only.
"""

# ruff: noqa: D103, S105, S106
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.portfolio_db import wire_contract as wc
from portfolio_utils.portfolio_db.read_api import codec
from portfolio_utils.portfolio_db.read_api.router import (
    API_PREFIX,
    OWNER_ENV,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    create_app,
)
from portfolio_utils.portfolio_db.read_api.service import ReadService
from portfolio_utils.snaptrade_cache.read_api.service import (
    MirrorReadService,
    MirrorScope,
)

from ..snaptrade.mirror_read_fakes import (
    BINDING as MIRROR_BINDING,
    OWNER as MIRROR_OWNER,
    FakeMirrorRepository,
    seeded_store as mirror_store,
)
from .read_api_fakes import ACCOUNT, NOW, OWNER, FakeRepository, seeded_store

TOKEN = "synthetic-test-token-0001"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = f"{API_PREFIX}/portfolio"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, OWNER)
    svc = ReadService(FakeRepository(seeded_store()), clock=lambda: NOW)
    with TestClient(create_app(service=svc)) as c:
        yield c


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_bad_token_is_401_unauthorized_error_object(client, headers):
    res = client.get(f"{BASE}/accounts", headers=headers)
    assert res.status_code == 401
    (error,) = res.json()["errors"]
    assert set(error) == wc.ERROR_KEYS
    assert error == wc.error_object(401, "authorized connection required")


def test_503_carries_retry_after_and_not_configured(client, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV)
    res = client.get(f"{BASE}/accounts", headers=AUTH)
    assert res.status_code == 503
    assert res.headers["Retry-After"] == wc.RETRY_AFTER_S
    (error,) = res.json()["errors"]
    assert error == wc.error_object(
        503, "read API is not configured", wc.NOT_CONFIGURED
    )
    assert error["retryable"] is False


def test_status_code_mapping_matches_the_contract(client):
    res = client.get(f"{BASE}/accounts/{ACCOUNT}/positions?limit=x", headers=AUTH)
    assert res.status_code == 400
    assert res.json()["errors"][0]["code"] == wc.STATUS_CODES[400]
    res = client.get(f"{BASE}/accounts/unknown/positions", headers=AUTH)
    assert res.status_code == 404
    assert res.json()["errors"][0]["code"] == wc.STATUS_CODES[404]


def test_envelope_instants_are_rfc3339_z(client):
    body = client.get(f"{BASE}/accounts/{ACCOUNT}/positions", headers=AUTH).json()
    meta = body["meta"]
    stamps = [meta.get(k) for k in ("retrieved_at", "published_at", "source_as_of")]
    assert any(stamps)
    for stamp in filter(None, stamps):
        assert wc.INSTANT_RE.match(stamp), stamp


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 12, 16, 10, 0),
        datetime(2026, 12, 16, 10, 0, 0, 123456),
        datetime(2026, 12, 16, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
    ],
)
def test_codec_and_contract_format_instants_identically(value):
    assert codec.instant(value) == wc.instant(value)
    assert wc.INSTANT_RE.match(wc.instant(value))


def test_mirror_summary_uses_the_canonical_retrieval_name():
    svc = MirrorReadService(FakeMirrorRepository(mirror_store()))
    scope = MirrorScope(
        MIRROR_OWNER, MIRROR_BINDING, b"synthetic-ref-key-0001-0123456789abcdef"
    )
    summary = svc.sync_status(scope)["meta"]["summary"]
    assert summary[wc.LAST_RETRIEVAL] == "2026-12-16T08:00:00Z"
    assert summary["last_success_at"] == summary[wc.LAST_RETRIEVAL]  # deprecated
