"""Backtest lab widgets (#1512, AC-21): read-only views of stored runs.

Synthetic only: a temp-dir run store written through
``openbb_backtest.run_store`` from a deterministic buy-and-hold run on an
in-memory fixture feed. Nothing reaches MySQL, FMP or a broker, and no route
runs a backtest.
"""

# pylint: disable=redefined-outer-name,protected-access
from __future__ import annotations

import asyncio
import math
import os
import sqlite3
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
from openbb_portfolio_intel.widget_backend import _shared, backtest_lab
from openbb_portfolio_intel.widget_backend.main import app

TOKEN = "lab-test-token"  # noqa: S105  # nosec B105 - synthetic test token
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = (
    "/pi/backtest/lab/runs",
    "/pi/backtest/lab/equity",
    "/pi/backtest/lab/walkforward",
    "/pi/backtest/lab/cpcv",
    "/pi/backtest/lab/verdicts",
)
SESSIONS = pd.bdate_range("2021-01-04", periods=60)
PARAMS = {"symbols": ["AAA", "BBB"]}


class _Feed:
    def __init__(self) -> None:
        rows = []
        for sym, step in (("AAA", 1.01), ("BBB", 0.995)):
            price = 100.0
            for i, sess in enumerate(SESSIONS):
                px = price * (1.02 if i % 7 == 3 else 1.0)
                rows.append(
                    {
                        "symbol": sym,
                        "session": sess,
                        "open": px,
                        "high": px,
                        "low": px,
                        "close": px,
                        "volume": 1e6,
                    }
                )
                price *= step
        self._f = pd.DataFrame(rows)

    def history(self, symbols, end, lookback):
        f = self._f
        m = f["symbol"].isin(symbols) & (f["session"] <= pd.Timestamp(end))
        return (
            f.loc[m]
            .sort_values("session")
            .groupby("symbol", group_keys=False)
            .tail(lookback)
            .reset_index(drop=True)
        )

    def sessions(self, start, end):
        s = self._f["session"]
        return pd.DatetimeIndex(
            sorted(s[(s >= pd.Timestamp(start)) & (s <= pd.Timestamp(end))].unique())
        )


def _config():
    from openbb_backtest.models import BacktestConfig

    return BacktestConfig(
        strategy="buy_and_hold",
        universe=["AAA", "BBB"],
        start=date(2021, 1, 4),
        end=date(2021, 3, 26),
        benchmark=None,
        initial_cash=Decimal("100000"),
    )


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("OPENBB_BACKTEST_RUN_STORE", str(tmp_path / "runs.sqlite"))
    return TestClient(app)


@pytest.fixture
def stored(client, monkeypatch):
    """One synthetic run with a walk-forward and a CPCV validation."""
    from openbb_backtest import run_store as rs
    from openbb_backtest.routers import run_router, validate_router as vr

    result = run_router.execute_run(
        _config(), engine="vectorized", feed=_Feed(), strategy_params=PARAMS
    )
    run_id = rs.record_run(
        result, price_basis={"AAA": "unadjusted", "BBB": "splits_only"}
    )
    monkeypatch.setattr(vr, "_build_feed", lambda config, provider: _Feed())
    for method in ("wfo", "cpcv"):
        report = asyncio.run(
            vr.validate(_config(), method=method, strategy_params=PARAMS)
        ).results
        rs.record_validation(
            run_id, report, is_sharpes=[0.9] if method == "wfo" else None
        )
    return run_id, result


# --- token gate (#1486 pattern) -------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_no_token_is_403(client, route):
    assert client.get(route).status_code == 403


@pytest.mark.parametrize("route", ROUTES)
def test_wrong_token_is_403(client, route):
    resp = client.get(route, headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 403
    assert TOKEN not in resp.text


@pytest.mark.parametrize("route", ROUTES)
def test_right_token_is_200(client, stored, route):
    assert client.get(route, headers=AUTH).status_code == 200


@pytest.mark.parametrize("route", ROUTES)
def test_no_server_token_is_blocked(client, monkeypatch, stored, route):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", "")
    resp = client.get(
        route, params={"raw": "true"} if "lab/e" in route or "walk" in route else None
    )
    assert resp.status_code == 200
    assert "blocked" in resp.text
    assert stored[0] not in resp.text


# --- data --------------------------------------------------------------------


def test_runs_show_price_basis_and_metrics(client, stored):
    run_id, result = stored
    (row,) = client.get(ROUTES[0], headers=AUTH).json()
    assert row["run_id"] == run_id
    assert row["price_basis"] == "mixed (splits_only 1, unadjusted 1)"
    assert row["sharpe"] == pytest.approx(result.metrics.sharpe)
    assert row["period"] == "2021-01-04 to 2021-03-26"


def test_equity_reproduces_stored_curve(client, stored):
    run_id, result = stored
    rows = client.get(ROUTES[1], headers=AUTH, params={"raw": "true"}).json()
    assert [r["equity"] for r in rows] == pytest.approx(
        [float(p.equity) for p in result.equity_curve]
    )
    assert rows[0]["growth"] == 1.0
    assert {r["price_basis"] for r in rows} == {"mixed (splits_only 1, unadjusted 1)"}
    fig = client.get(ROUTES[1], headers=AUTH, params={"run_id": run_id}).json()
    assert "mixed" in fig["data"][0]["name"]
    assert fig["data"][0]["y"][-1] == pytest.approx(
        float(result.equity_curve[-1].equity) / float(result.equity_curve[0].equity)
    )


def test_walkforward_unknown_is_stays_unknown(client, stored):
    rows = client.get(ROUTES[2], headers=AUTH, params={"raw": "true"}).json()
    assert rows[0]["is_sharpe"] == 0.9
    assert all(r["is_sharpe"] is None and r["is_state"] == "unknown" for r in rows[1:])
    fig = client.get(ROUTES[2], headers=AUTH).json()
    assert fig["data"][0]["y"][1:] == [None] * (len(rows) - 1)


def test_cpcv_fold_count_is_n_choose_k(client, stored):
    (row,) = client.get(ROUTES[3], headers=AUTH).json()
    assert row["folds"] == math.comb(6, 2) == row["expected_folds"]
    assert row["fold_check"] == "ok: C(6,2) = 15"
    assert row["median_oos_sharpe"] is not None


def test_verdicts_pbo_in_unit_interval_and_pass_fail(client, stored):
    rows = client.get(ROUTES[4], headers=AUTH).json()
    assert {r["method"] for r in rows} == {"wfo", "cpcv"}
    for r in rows:
        assert r["pbo"] is None or 0.0 <= r["pbo"] <= 1.0
        assert r["result"] == ("PASS" if r["verdict"] == "robust" else "FAIL")
        if r["pbo"] is None:
            assert "PBO undefined" in r["note"]


def test_no_store_is_unavailable_not_zero(client):
    for route in (ROUTES[0], ROUTES[3], ROUTES[4]):
        (row,) = client.get(route, headers=AUTH).json()
        assert row["state"] == backtest_lab.NO_STORE
        assert all(
            v is None
            for k, v in row.items()
            if k != "state" and not k.startswith("data_")
        )
    raw = client.get(ROUTES[1], headers=AUTH, params={"raw": "true"}).json()
    assert raw[0]["data_state"] == "unavailable"


def test_bad_run_id_is_400(client):
    resp = client.get(ROUTES[1], headers=AUTH, params={"run_id": "x; drop"})
    assert resp.status_code == 400


def test_routes_are_get_only():
    lab = [
        r for r in app.routes if getattr(r, "path", "").startswith("/pi/backtest/lab")
    ]
    assert {r.path for r in lab} == set(ROUTES)
    assert all(r.methods == {"GET"} for r in lab)


def test_gets_never_run_a_backtest(client, stored, monkeypatch):
    from openbb_backtest.routers import run_router, validate_router

    def boom(*_a, **_k):
        raise AssertionError("a widget GET started a backtest")

    monkeypatch.setattr(run_router, "execute_run", boom)
    monkeypatch.setattr(validate_router, "_run_folds", boom)
    for route in ROUTES:
        assert client.get(route, headers=AUTH).status_code == 200
    assert backtest_lab.SOURCE == "backtest-run-store"


def test_cpcv_fold_count_mismatch_is_flagged(client, stored):
    from openbb_backtest import run_store as rs

    run_id, _ = stored
    (report,) = rs.read_validations(rs.store_path(), "cpcv")
    assert report["n_groups"] == 6
    # A store whose recorded split disagrees with its folds must be flagged.
    conn = sqlite3.connect(rs.store_path())
    with conn:
        conn.execute("UPDATE bt_validations SET n_groups = 5 WHERE method = 'cpcv'")
    conn.close()
    (row,) = client.get(ROUTES[3], headers=AUTH).json()
    assert row["expected_folds"] == math.comb(5, 2)
    assert row["fold_check"].startswith("mismatch: 15 folds")
    assert row["run_id"] == run_id


def test_bad_run_id_without_token_is_403_not_400(client):
    """The token gate runs before any input check (#1512 review)."""
    resp = client.get(ROUTES[1], params={"run_id": "x; drop"})
    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("route", "reason"),
    [
        (ROUTES[1], "no backtest runs recorded yet"),
        (ROUTES[2], "no walk-forward validations recorded yet"),
    ],
)
def test_empty_store_charts_say_nothing_recorded(client, route, reason):
    from openbb_backtest import run_store as rs

    rs._connect_rw(rs.store_path()).close()  # pylint: disable=protected-access
    raw = client.get(route, headers=AUTH, params={"raw": "true"}).json()
    assert raw[0]["data_state"] == "unavailable"
    assert any(reason in str(v) for v in raw[0].values())
