"""Intraday paper session views (#1511, AC-20).

Synthetic only: a recorded fmp_trading session journal (NDJSON) and an
alerts store written to a temp dir. Nothing opens the live paper engine,
MySQL, a broker or FMP.
"""

# pylint: disable=redefined-outer-name
from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

if importlib.util.find_spec("openbb_fmp_trading") is None:
    sys.path.append(str(Path(__file__).resolve().parents[3] / "fmp_trading"))

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
from openbb_core_journal import JournalEvent
from openbb_portfolio_intel.widget_backend import _shared, intraday_session
from openbb_portfolio_intel.widget_backend.main import app

TOKEN = "intraday-test-token"  # noqa: S105  # nosec B105 - synthetic test token
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SID = "s20260706133000"
ROUTES = (
    "/tt/intraday/positions",
    "/tt/intraday/alerts",
    "/tt/intraday/gates",
    "/tt/intraday/eod",
)
G6_REASON = "position size 25000 exceeds max_position_size=10000"


def _ev(minute: int, event_type: str, **payload) -> str:
    ts = datetime(
        2026, 7, 6, 13 + (30 + minute) // 60, (30 + minute) % 60, tzinfo=timezone.utc
    )
    return JournalEvent(
        ts=ts, session_id=SID, event_type=event_type, payload=payload
    ).model_dump_json()


def _fill(minute: int, symbol: str, side: str, qty: str, price: str) -> str:
    return _ev(
        minute,
        "fill",
        order_ref=f"{symbol}-{minute}",
        symbol=symbol,
        side=side,
        fill_price=price,
        fill_qty=qty,
        commission="0",
    )


SESSION = [
    _ev(0, "session_start", date="2026-07-06", watchlist=["NVDA", "XOM", "JPM"]),
    _ev(1, "signal", symbol="NVDA", score=0.8, direction="long"),
    _ev(
        2,
        "order",
        order_ref="NVDA-2",
        symbol="NVDA",
        side="buy",
        qty="40",
        intent="entry",
    ),
    _fill(2, "NVDA", "buy", "40", "178.60"),
    _ev(
        5,
        "veto",
        reason_code="G6",
        gate="max_position_size",
        reason=G6_REASON,
        plan_symbol="ACME",
        plan_intent="OPEN_LONG",
    ),
    _fill(6, "XOM", "sell_short", "60", "113.20"),
    _fill(7, "JPM", "buy", "25", "266.80"),
    _ev(
        44,
        "alert",
        alert_id="a1",
        symbol="NVDA",
        condition="price crosses up 180",
        context={},
    ),
    _fill(50, "JPM", "sell", "25", "270.80"),
    _ev(51, "tick", bars_recent={}),
]


@pytest.fixture
def journal(tmp_path):
    root = tmp_path / "journals"
    root.mkdir()
    (root / f"{SID}.ndjson").write_text("\n".join(SESSION) + "\n", encoding="utf-8")
    return root


@pytest.fixture
def wired(monkeypatch, tmp_path, journal):
    """Token configured; the synthetic journal and alerts store in a temp dir."""
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(intraday_session, "journal_root", lambda: journal)
    alerts = tmp_path / "alerts.json"
    alerts.write_text(
        json.dumps(
            [
                {
                    "id": "a1",
                    "spec": {
                        "kind": "price_threshold",
                        "symbol": "NVDA",
                        "crosses": "up",
                        "price": "180",
                    },
                    "created_at": "2026-07-06T13:00:00Z",
                    "is_active": True,
                    "fired_count": 1,
                },
                {
                    "id": "a2",
                    "spec": {
                        "kind": "percent_change",
                        "symbol": "XOM",
                        "threshold_pct": 2.0,
                        "window": "session",
                    },
                    "created_at": "2026-07-06T13:00:00Z",
                    "is_active": True,
                    "fired_count": 0,
                },
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(intraday_session, "alerts_path", lambda: alerts)
    return TestClient(app)


ASOF = {"as_of": "2026-07-06"}


# --- Token gate --------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_403_without_or_with_a_wrong_token(wired, route):
    assert wired.get(route).status_code == 403
    assert wired.get(route, headers={"Authorization": "Bearer nope"}).status_code == 403
    assert wired.get(route, headers=AUTH, params=ASOF).status_code == 200


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_blocked_without_a_server_token(monkeypatch, route):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", "")

    def boom():
        raise AssertionError("no source may be read when blocked")

    monkeypatch.setattr(intraday_session, "journal_root", boom)
    monkeypatch.setattr(intraday_session, "alerts_path", boom)
    resp = TestClient(app).get(route, headers=AUTH)
    assert resp.status_code == 200
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_there_is_no_order_route():
    """Paper only and read only: no non-GET route under /tt/intraday."""
    for route in app.routes:
        if getattr(route, "path", "").startswith("/tt/intraday"):
            assert set(getattr(route, "methods", set())) <= {"GET", "HEAD"}


# --- Positions ---------------------------------------------------------------


def test_positions_fold_the_journal_fills(wired):
    resp = wired.get("/tt/intraday/positions", headers=AUTH, params=ASOF)
    assert resp.status_code == 200
    rows = {r["symbol"]: r for r in resp.json()}
    assert set(rows) == {"NVDA", "XOM"}  # JPM closed flat
    assert rows["NVDA"]["side"] == "LONG" and rows["NVDA"]["qty"] == 40
    assert rows["NVDA"]["entry"] == 178.6
    assert rows["XOM"]["side"] == "SHORT" and rows["XOM"]["qty"] == 60
    # Bracket legs are not journaled: unknown, never an invented price.
    assert rows["NVDA"]["stop"] is None and rows["NVDA"]["target"] is None
    assert "not journaled" in rows["NVDA"]["bracket"]
    assert resp.headers["x-pi-data-state"] == "live"


def test_ended_flat_session_says_flat(wired, journal):
    path = journal / f"{SID}.ndjson"
    extra = [
        _fill(60, "NVDA", "sell", "40", "180.00"),
        _fill(61, "XOM", "buy_to_cover", "60", "112.00"),
        _ev(62, "session_end", flat_at_close=True, open_positions={}),
    ]
    path.write_text(
        path.read_text(encoding="utf-8") + "\n".join(extra) + "\n", encoding="utf-8"
    )
    rows = wired.get("/tt/intraday/positions", headers=AUTH, params=ASOF).json()
    assert len(rows) == 1 and rows[0]["symbol"] is None
    assert rows[0]["bracket"].startswith("flat")


def test_no_journal_is_unavailable_not_zero(wired, monkeypatch, tmp_path):
    monkeypatch.setattr(intraday_session, "journal_root", lambda: tmp_path / "none")
    resp = wired.get("/tt/intraday/positions", headers=AUTH)
    row = resp.json()[0]
    assert row["qty"] is None and "no intraday paper session" in row["bracket"]
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_older_session_is_stale(wired):
    resp = wired.get(
        "/tt/intraday/positions", headers=AUTH, params={"as_of": "2026-07-08"}
    )
    assert resp.headers["x-pi-data-state"] == "stale"


def test_as_of_before_any_session_is_unavailable(wired):
    resp = wired.get(
        "/tt/intraday/positions", headers=AUTH, params={"as_of": "2026-07-01"}
    )
    assert resp.headers["x-pi-data-state"] == "unavailable"


def test_bad_as_of_is_400(wired):
    resp = wired.get("/tt/intraday/positions", headers=AUTH, params={"as_of": "nope"})
    assert resp.status_code == 400


# --- Risk gates --------------------------------------------------------------


def test_g6_rejection_shows_with_its_value(wired):
    rows = {
        r["gate"]: r
        for r in wired.get("/tt/intraday/gates", headers=AUTH, params=ASOF).json()
    }
    assert [g for g in rows if g.startswith("G")][:8] == [f"G{i}" for i in range(1, 9)]
    g6 = rows["G6"]
    assert g6["vetoes"] == 1
    assert "25000" in g6["last_veto"] and "10000" in g6["last_veto"]
    assert g6["state"].startswith("❌")
    assert (
        rows["G2"]["vetoes"] == 0 and rows["G2"]["state"] == "✅ no veto this session"
    )


def test_gates_without_a_session_are_unknown(wired, monkeypatch, tmp_path):
    monkeypatch.setattr(intraday_session, "journal_root", lambda: tmp_path / "none")
    rows = wired.get("/tt/intraday/gates", headers=AUTH).json()
    assert all(r["vetoes"] is None and r["state"] == "unknown" for r in rows)


# --- Alerts ------------------------------------------------------------------


def test_alerts_join_the_store_and_journal_firings(wired):
    rows = {
        r["alert"]: r
        for r in wired.get("/tt/intraday/alerts", headers=AUTH, params=ASOF).json()
    }
    assert rows["a1"]["condition"] == "crosses up 180"
    assert (
        rows["a1"]["state"] == "fired"
        and rows["a1"]["fired"] == "2026-07-06T14:14:00+00:00"
    )
    assert rows["a2"]["state"] == "armed" and rows["a2"]["fired"] is None
    assert "2" in rows["a2"]["condition"] and "session" in rows["a2"]["condition"]


def test_bad_alert_store_is_unavailable(wired, tmp_path):
    (tmp_path / "alerts.json").write_text("{not json", encoding="utf-8")
    resp = wired.get("/tt/intraday/alerts", headers=AUTH, params=ASOF)
    assert resp.status_code == 200
    assert resp.json()[0]["state"] == "unavailable"


# --- EOD ---------------------------------------------------------------------


def test_eod_summarises_the_session(wired):
    text = wired.get("/tt/intraday/eod", headers=AUTH, params=ASOF).text
    assert SID in text and "in progress" in text
    assert "Fills: 4" in text and "G6 ×1" in text
    # JPM round trip: 25 x (270.80 - 266.80) = +100.00, rebuilt from fills.
    assert "+100.00" in text and "reconstructed" in text
    assert "Alerts fired: 1" in text


def test_eod_without_fills_has_unknown_pnl_not_zero(wired, journal):
    (journal / f"{SID}.ndjson").write_text(SESSION[0] + "\n", encoding="utf-8")
    text = wired.get("/tt/intraday/eod", headers=AUTH, params=ASOF).text
    assert "Realized P&L: unknown" in text and "+0.00" not in text


def test_fold_realizes_short_cover_and_flip():
    fills = [
        ("XOM", "sell_short", "60", "113.20"),
        ("XOM", "buy_to_cover", "100", "112.20"),  # cover 60 (+60), open long 40
    ]
    book = intraday_session.fold_fills(
        [
            {"symbol": s, "side": d, "fill_qty": q, "fill_price": p}
            for s, d, q, p in fills
        ]
    )
    assert str(book.realized) == "60.00"
    pos = book.positions["XOM"]
    assert pos.qty == 40 and str(pos.avg) == "112.20"
