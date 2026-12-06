"""AC-18 (#1509): watchlist default list, tags, held flag and token gate.

Synthetic fixtures only: a temp SQLite snapshot store and synthetic position
rows; no MySQL, no portfolio-api, no engine compute.
"""

# ruff: noqa: D103

from __future__ import annotations

import importlib
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
import pytest
from fastapi.testclient import TestClient
from openbb_portfolio_intel.widget_backend import _shared, account_scope
from openbb_portfolio_intel.widget_backend.main import app
from openbb_techtrade.snapshot.registry import DEFAULT_DATASET_REGISTRY
from openbb_techtrade.snapshot.semantics import last_completed_session
from openbb_techtrade.snapshot.store import SnapshotStatus, SqliteSnapshotStore
from openbb_techtrade.snapshot.watchlist import (
    WATCHLIST_DATASET,
    WATCHLIST_SET_DATASET,
    WATCHLIST_SET_KEY,
    ResolvedWatchlist,
    WatchlistEntry,
    WatchlistSetAdapter,
)

TOKEN = "watchlist-test-token"  # noqa: S105  # nosec B105 - synthetic token
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = ("/tt/watchlist/signals", "/tt/watchlist/votes")
_STORE_PATH = (
    "openbb_portfolio_intel.widget_backend.widgets_endpoints.get_default_snapshot_store"
)
POSITIONS = [
    {"account_name": "Synthetic A", "owner": "Owner One", "symbol": "NVDA"},
    {"account_name": "Synthetic A", "owner": "Owner One", "symbol": "SPAXX"},
    {"account_name": "Synthetic B", "owner": "Owner Two", "symbol": "XOM"},
]


def _session():
    return last_completed_session(datetime.now(timezone.utc))


def _promote(store, dataset, key, session, payload, rows):
    run_id = f"t-{dataset}-{key}"
    store.stage(
        dataset,
        key,
        session,
        run_id,
        payload,
        status=SnapshotStatus.OK,
        row_count=rows,
        engine_version="test",
        payload_schema_version="1",
    )
    definition = DEFAULT_DATASET_REGISTRY.require(dataset)
    assert store.validate(
        dataset, key, session, run_id, lambda r: definition.validator(r, None)
    ).ok
    assert store.promote(dataset, key, session, run_id)


def _seed_signal(store, symbol: str, score: float = 0.6) -> None:
    session = _session()
    payload = {
        "rows": [
            {
                "symbol": symbol,
                "as_of": session.isoformat(),
                "score": score,
                "direction": "long",
                "long_votes": 1,
                "short_votes": 0,
                "flat_votes": 0,
                "votes": [
                    {"family": "trend", "name": "ema", "vote": 1.0, "weight": 1.0}
                ],
            }
        ],
        "symbol": symbol,
        "as_of_session": session.isoformat(),
        "exchange_calendar": "XNYS",
        "preset": "trend_follow",
    }
    _promote(
        store, WATCHLIST_DATASET, f"symbol={symbol.casefold()}", session, payload, 1
    )


def _seed_manifest(store, entries: list[WatchlistEntry], source="owner_config"):
    session = _session()
    computed = WatchlistSetAdapter(
        ResolvedWatchlist(entries=tuple(entries), source=source)
    )
    snap = computed.compute(WATCHLIST_SET_KEY, session)
    _promote(
        store,
        WATCHLIST_SET_DATASET,
        WATCHLIST_SET_KEY,
        session,
        snap.payload,
        snap.row_count,
    )


@pytest.fixture
def store(tmp_path: Path, monkeypatch):
    endpoints = importlib.import_module(
        "openbb_portfolio_intel.widget_backend.widgets_endpoints"
    )
    monkeypatch.setattr(endpoints, "_SNAPSHOT_STORE_CACHE", None)
    monkeypatch.delenv("TECHTRADE_WATCHLIST_SYMBOLS", raising=False)
    snapshot_store = SqliteSnapshotStore(tmp_path / "snapshots.db")
    with patch(_STORE_PATH, return_value=snapshot_store):
        yield snapshot_store
    monkeypatch.setattr(endpoints, "_SNAPSHOT_STORE_CACHE", None)
    snapshot_store.close()


@pytest.fixture
def client(monkeypatch, store):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(_shared, "_AUTH_MODE", "required")
    monkeypatch.delenv(account_scope.PRINCIPAL_ENV, raising=False)
    monkeypatch.setattr(account_scope, "load_positions", lambda: list(POSITIONS))
    return TestClient(app)


# --- token gate ------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_403_without_or_with_a_wrong_token(client, route):
    assert client.get(route).status_code == 403
    assert (
        client.get(route, headers={"Authorization": "Bearer nope"}).status_code == 403
    )
    assert client.get(route, headers=AUTH).status_code == 200


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_blocked_without_a_server_token(monkeypatch, store, route):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", "")

    def _boom(*_a, **_k):
        raise AssertionError("no source may be read when blocked")

    endpoints = importlib.import_module(
        "openbb_portfolio_intel.widget_backend.widgets_endpoints"
    )
    monkeypatch.setattr(endpoints, "_get_snapshot_store", _boom)
    monkeypatch.setattr(account_scope, "load_positions", _boom)
    resp = TestClient(app).get(route, headers=AUTH)
    assert resp.status_code == 200
    assert resp.headers["x-pi-data-state"] == "unavailable"
    assert all("blocked" in str(row.get("note", "")) for row in resp.json())


# --- default list, tags and held flag ---------------------------------------


def test_default_list_comes_from_the_manifest_with_tags(client, store):
    _seed_manifest(
        store, [WatchlistEntry("NVDA", ("ai", "semis")), WatchlistEntry("JPM")]
    )
    _seed_signal(store, "NVDA")
    rows = client.get("/tt/watchlist/signals", headers=AUTH).json()
    assert [r["symbol"] for r in rows] == ["NVDA", "JPM"]
    assert rows[0]["tags"] == "ai, semis"
    assert rows[1]["tags"] is None
    assert rows[0]["list_source"] == "owner_config"
    # JPM has no snapshot: unknown, never a 0 score.
    assert rows[1]["state"] == "unknown" and rows[1]["score"] is None


def test_env_list_is_the_fallback_without_a_manifest(client, store, monkeypatch):
    monkeypatch.setenv("TECHTRADE_WATCHLIST_SYMBOLS", "ibm,aapl")
    rows = client.get("/tt/watchlist/signals", headers=AUTH).json()
    assert [r["symbol"] for r in rows] == ["IBM", "AAPL"]
    assert {r["list_source"] for r in rows} == {"env"}


def test_no_watchlist_anywhere_is_a_loud_unknown_row(client, store):
    resp = client.get("/tt/watchlist/signals", headers=AUTH)
    (row,) = resp.json()
    assert row["state"] == "unknown" and "watchlist" in row["note"].lower()
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_held_flag_follows_the_owner_scope(client, store):
    _seed_manifest(store, [WatchlistEntry("NVDA"), WatchlistEntry("XOM")])
    rows = client.get(
        "/tt/watchlist/signals", params={"owner": "Owner One"}, headers=AUTH
    ).json()
    assert {r["symbol"]: r["held"] for r in rows} == {"NVDA": "yes", "XOM": "no"}
    rows = client.get(
        "/tt/watchlist/signals", params={"account": "Synthetic B"}, headers=AUTH
    ).json()
    assert {r["symbol"]: r["held"] for r in rows} == {"NVDA": "no", "XOM": "yes"}


def test_held_is_unknown_without_a_scope_or_positions(client, store, monkeypatch):
    _seed_manifest(store, [WatchlistEntry("NVDA")])
    (row,) = client.get("/tt/watchlist/signals", headers=AUTH).json()
    assert row["held"] == "unknown"

    def _down():
        raise RuntimeError("portfolio-api down")

    monkeypatch.setattr(account_scope, "load_positions", _down)
    (row,) = client.get(
        "/tt/watchlist/signals", params={"owner": "Owner One"}, headers=AUTH
    ).json()
    assert row["held"] == "unknown"


def test_held_respects_the_principal_account_list(client, store, monkeypatch):
    _seed_manifest(store, [WatchlistEntry("NVDA")])
    monkeypatch.setenv(account_scope.PRINCIPAL_ENV, "Synthetic B")
    (row,) = client.get(
        "/tt/watchlist/signals", params={"owner": "Owner One"}, headers=AUTH
    ).json()
    # Owner One's accounts are not the principal's: unknown, not "no".
    assert row["held"] == "unknown"


def test_responses_never_echo_owner_or_account_names(client, store):
    _seed_manifest(store, [WatchlistEntry("NVDA")])
    text = client.get(
        "/tt/watchlist/signals", params={"owner": "Owner One"}, headers=AUTH
    ).text
    assert "Owner One" not in text and "Synthetic A" not in text


def test_explicit_symbols_still_work(client, store):
    _seed_signal(store, "AAPL")
    (row,) = client.get(
        "/tt/watchlist/signals", params={"symbols": "aapl"}, headers=AUTH
    ).json()
    assert row["symbol"] == "AAPL" and row["state"] == "fresh"
    assert row["list_source"] == "request"
