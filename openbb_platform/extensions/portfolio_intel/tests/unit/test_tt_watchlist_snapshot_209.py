"""Read-only watchlist signal snapshot endpoints (#209, for AC-18 #1509)."""

# ruff: noqa: D103

from __future__ import annotations

import importlib
import os
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

import pytest
from fastapi.testclient import TestClient
from openbb_portfolio_intel.widget_backend import _shared
from openbb_portfolio_intel.widget_backend.main import app
from openbb_techtrade.snapshot.registry import DEFAULT_DATASET_REGISTRY
from openbb_techtrade.snapshot.semantics import last_completed_session
from openbb_techtrade.snapshot.store import SnapshotStatus, SqliteSnapshotStore
from openbb_techtrade.snapshot.watchlist import WATCHLIST_DATASET

_STORE_PATH = (
    "openbb_portfolio_intel.widget_backend.widgets_endpoints.get_default_snapshot_store"
)
OLD_SESSION = date(2026, 9, 11)
# AC-18 (#1509) token-gated these reads (#1486 pattern); the fixture sets it.
TOKEN = "watchlist-209-token"  # noqa: S105  # nosec B105 - synthetic
_client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


def _fresh_session() -> date:
    return last_completed_session(datetime.now(timezone.utc))


def _seed(store: SqliteSnapshotStore, symbol: str, session: date, score: float):
    key = f"symbol={symbol.casefold()}"
    payload = {
        "rows": [
            {
                "symbol": symbol,
                "as_of": session.isoformat(),
                "score": score,
                "direction": "long" if score > 0.2 else "flat",
                "long_votes": 2,
                "short_votes": 1,
                "flat_votes": 0,
                "votes": [
                    {
                        "family": "trend",
                        "name": "ema_cross",
                        "vote": 1.0,
                        "weight": 0.4,
                    },
                    {"family": "momentum", "name": "rsi", "vote": 0.5, "weight": 0.3},
                    {"family": "volume", "name": "obv", "vote": -0.5, "weight": 0.3},
                ],
            }
        ],
        "symbol": symbol,
        "as_of_session": session.isoformat(),
        "exchange_calendar": "XNYS",
        "preset": "trend_follow",
    }
    run_id = f"wl-{symbol}-{session.isoformat()}"
    store.stage(
        WATCHLIST_DATASET,
        key,
        session,
        run_id,
        payload,
        status=SnapshotStatus.OK,
        row_count=1,
        engine_version="test",
        payload_schema_version="1",
    )
    definition = DEFAULT_DATASET_REGISTRY.require(WATCHLIST_DATASET)
    assert store.validate(
        WATCHLIST_DATASET, key, session, run_id, lambda r: definition.validator(r, None)
    ).ok
    assert store.promote(WATCHLIST_DATASET, key, session, run_id)


@pytest.fixture
def store(tmp_path: Path, monkeypatch):
    endpoints = importlib.import_module(
        "openbb_portfolio_intel.widget_backend.widgets_endpoints"
    )
    monkeypatch.setattr(endpoints, "_SNAPSHOT_STORE_CACHE", None)
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    snapshot_store = SqliteSnapshotStore(tmp_path / "snapshots.db")
    with patch(_STORE_PATH, return_value=snapshot_store):
        yield snapshot_store
    monkeypatch.setattr(endpoints, "_SNAPSHOT_STORE_CACHE", None)
    snapshot_store.close()


def _forbid_compute(monkeypatch) -> None:
    def _boom(*_args, **_kwargs):
        raise AssertionError("live compute called from a widget request")

    signals = importlib.import_module("openbb_techtrade.engine.signals")
    watchlist = importlib.import_module("openbb_techtrade.snapshot.watchlist")
    monkeypatch.setattr(signals, "build_signals", _boom)
    monkeypatch.setattr(watchlist, "_default_signal", _boom)


def test_watchlist_rows_fresh_stale_unknown(store, monkeypatch) -> None:
    _forbid_compute(monkeypatch)
    _seed(store, "AAPL", _fresh_session(), 0.6)
    _seed(store, "MSFT", OLD_SESSION, 0.1)

    response = _client.get(
        "/tt/watchlist/signals", params={"symbols": "aapl,MSFT,NVDA"}
    )

    assert response.status_code == 200
    rows = {row["symbol"]: row for row in response.json()}
    assert rows["AAPL"]["state"] == "fresh"
    assert rows["AAPL"]["missed_sessions"] == 0
    assert rows["AAPL"]["score"] == 0.6
    assert rows["AAPL"]["as_of_session"] == _fresh_session().isoformat()
    assert rows["AAPL"]["computed_at"]
    assert (rows["AAPL"]["long_votes"], rows["AAPL"]["short_votes"]) == (2, 1)
    assert rows["MSFT"]["state"] == "stale"
    assert rows["MSFT"]["missed_sessions"] >= 1
    # Unknown never invents a value.
    assert rows["NVDA"]["state"] == "unknown"
    assert rows["NVDA"]["score"] is None
    assert rows["NVDA"]["direction"] is None
    assert rows["NVDA"]["as_of_session"] is None


def test_watchlist_never_computes_without_snapshot(store, monkeypatch) -> None:
    _forbid_compute(monkeypatch)
    response = _client.get("/tt/watchlist/signals", params={"symbols": "AAPL"})
    assert response.status_code == 200
    (row,) = response.json()
    assert row["state"] == "unknown"
    assert "run the" in row["note"]


def test_watchlist_rejects_bad_or_too_many_symbols(store) -> None:
    assert (
        _client.get("/tt/watchlist/votes", params={"symbol": "AAPL,MSFT"}).status_code
        == 400
    )
    assert (
        _client.get("/tt/watchlist/signals", params={"symbols": "<script>"}).status_code
        == 400
    )
    many = ",".join(f"S{i}" for i in range(26))
    assert (
        _client.get("/tt/watchlist/signals", params={"symbols": many}).status_code
        == 400
    )


def test_votes_returns_per_indicator_rows_from_snapshot(store, monkeypatch) -> None:
    _forbid_compute(monkeypatch)
    _seed(store, "AAPL", _fresh_session(), 0.6)

    response = _client.get("/tt/watchlist/votes", params={"symbol": "AAPL"})

    assert response.status_code == 200
    rows = response.json()
    assert [row["name"] for row in rows] == ["ema_cross", "rsi", "obv"]
    assert rows[0]["family"] == "trend"
    assert all(row["state"] == "fresh" for row in rows)
    assert all(row["direction"] == "long" for row in rows)


def test_votes_stale_and_unknown(store, monkeypatch) -> None:
    _forbid_compute(monkeypatch)
    _seed(store, "MSFT", OLD_SESSION, 0.1)

    stale = _client.get("/tt/watchlist/votes", params={"symbol": "MSFT"}).json()
    assert {row["state"] for row in stale} == {"stale"}

    (unknown,) = _client.get("/tt/watchlist/votes", params={"symbol": "NVDA"}).json()
    assert unknown["state"] == "unknown"
    assert "vote" not in unknown


def test_watchlist_routes_are_get_only() -> None:
    for path in ("/tt/watchlist/signals", "/tt/watchlist/votes"):
        methods: set[str] = set()
        for route in app.routes:
            if getattr(route, "path", None) == path:
                methods |= set(getattr(route, "methods", set()) or set())
        assert methods and methods <= {"GET", "HEAD"}, path
