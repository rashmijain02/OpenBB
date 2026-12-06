"""Backtest run store (#1512, AC-21): persisted runs, equity and validations.

A synthetic deterministic strategy (buy-and-hold) runs on an in-memory fixture
feed through the real ``execute_run`` and ``validate`` paths; the stored run
must reproduce its equity curve, a stored CPCV report must hold ``C(n, k)``
folds, and a stored PBO must equal the analytic oracle (an inverted pair of
configurations has PBO 1, a dominant column has PBO 0).
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

_SESSIONS = pd.bdate_range("2021-01-04", periods=60)
_PARAMS = {"symbols": ["AAA", "BBB"]}


def _ohlcv() -> pd.DataFrame:
    rows = []
    for sym, step in (("AAA", 1.01), ("BBB", 0.995)):
        price = 100.0
        for i, sess in enumerate(_SESSIONS):
            wiggle = 1.0 + (0.02 if i % 7 == 3 else 0.0) - (0.015 if i % 5 == 2 else 0)
            px = price * wiggle
            rows.append(
                {
                    "symbol": sym,
                    "session": sess,
                    "open": px,
                    "high": px,
                    "low": px,
                    "close": px,
                    "volume": 1_000_000.0,
                }
            )
            price *= step
    return pd.DataFrame(rows)


class _Feed:
    """In-memory ``DataFeed`` with no look-ahead."""

    def __init__(self) -> None:
        self._ohlcv = _ohlcv()

    def history(self, symbols, end, lookback):
        frame = self._ohlcv
        mask = frame["symbol"].isin(symbols) & (frame["session"] <= pd.Timestamp(end))
        return (
            frame.loc[mask]
            .sort_values("session")
            .groupby("symbol", group_keys=False)
            .tail(lookback)
            .reset_index(drop=True)
        )

    def sessions(self, start, end):
        s = self._ohlcv["session"]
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
def store(tmp_path, monkeypatch):
    path = tmp_path / "runs.sqlite"
    monkeypatch.setenv("OPENBB_BACKTEST_RUN_STORE", str(path))
    return path


@pytest.fixture
def result():
    from openbb_backtest.routers import run_router

    return run_router.execute_run(
        _config(), engine="vectorized", feed=_Feed(), strategy_params=_PARAMS
    )


def test_stored_run_reproduces_equity_curve(store, result):
    from openbb_backtest import run_store as rs

    assert len(result.equity_curve) > 10
    run_id = rs.record_run(
        result, price_basis={"AAA": "unadjusted", "BBB": "unadjusted"}
    )
    curves = rs.read_equity(store, [run_id])
    assert curves[run_id]["equity"] == [str(p.equity) for p in result.equity_curve]
    assert curves[run_id]["dates"] == [p.date.isoformat() for p in result.equity_curve]
    assert curves[run_id]["price_basis"] == "unadjusted"
    (row,) = rs.read_runs(store)
    assert row["run_id"] == run_id
    assert row["sharpe"] == pytest.approx(result.metrics.sharpe)
    assert row["period"] == "2021-01-04 to 2021-03-26"


def test_rerecording_is_idempotent_and_deterministic(store, result):
    from openbb_backtest import run_store as rs
    from openbb_backtest.routers import run_router

    first = rs.record_run(result)
    again = run_router.execute_run(
        _config(), engine="vectorized", feed=_Feed(), strategy_params=_PARAMS
    )
    assert rs.record_run(again) == first
    assert len(rs.read_runs(store)) == 1
    assert len(rs.read_equity(store, [first])[first]["equity"]) == len(
        result.equity_curve
    )


def test_unknown_price_basis_stays_unknown(store, result):
    from openbb_backtest import run_store as rs

    run_id = rs.record_run(result)
    assert rs.read_runs(store)[0]["price_basis"] == "unknown"
    assert rs.read_equity(store, [run_id])[run_id]["price_basis"] == "unknown"


def test_mixed_price_basis_label():
    from openbb_backtest import run_store as rs

    raw = json.dumps({"A": "unadjusted", "B": "splits_only", "C": "unadjusted"})
    assert rs.basis_label(raw) == "mixed (splits_only 1, unadjusted 2)"
    assert rs.basis_label(None) == "unknown"


def _validate(monkeypatch, method):
    from openbb_backtest.routers import validate_router as vr

    monkeypatch.setattr(vr, "_build_feed", lambda config, provider: _Feed())
    return asyncio.run(
        vr.validate(_config(), method=method, strategy_params=_PARAMS)
    ).results


def test_cpcv_fold_count_is_n_choose_k(store, result, monkeypatch):
    from openbb_backtest import run_store as rs

    run_id = rs.record_run(result)
    report = _validate(monkeypatch, "cpcv")
    rs.record_validation(run_id, report)
    (row,) = rs.read_validations(store, "cpcv")
    n, k = row["n_groups"], row["n_test_groups"]
    assert (n, k) == (6, 2)
    assert len(row["folds"]) == math.comb(n, k) == rs.expected_cpcv_folds(n, k)
    assert all(f["is_sharpe"] is None for f in row["folds"])
    assert row["pbo"] is None or 0.0 <= row["pbo"] <= 1.0


def test_walkforward_folds_keep_oos_and_unknown_is(store, result, monkeypatch):
    from openbb_backtest import run_store as rs

    run_id = rs.record_run(result)
    report = _validate(monkeypatch, "wfo")
    rs.record_validation(run_id, report, is_sharpes=[1.5])
    (row,) = rs.read_validations(store, "wfo")
    assert row["n_groups"] is None
    assert [f["oos_sharpe"] for f in row["folds"]] == pytest.approx(
        [f.metrics.sharpe for f in report.folds]
    )
    assert row["folds"][0]["is_sharpe"] == 1.5
    assert all(f["is_sharpe"] is None for f in row["folds"][1:])


@pytest.mark.parametrize("oracle", [0.0, 1.0])
def test_stored_pbo_matches_oracle(store, result, oracle):
    from openbb_backtest import run_store as rs
    from openbb_backtest.models import FoldResult, ValidationReport
    from openbb_backtest.validation.pbo import pbo

    matrix = np.tile(np.arange(1, 9, dtype=float), (8, 1))
    if oracle == 0.0:
        matrix[:, 3] += 100.0
    else:
        matrix = np.zeros((8, 2))
        matrix[:4, 0], matrix[4:, 1] = 1.0, 1.0
    value = pbo(matrix, n_groups=8 if oracle == 0.0 else 2)
    assert value == oracle
    run_id = rs.record_run(result)
    report = ValidationReport(
        method="wfo",
        folds=[FoldResult(fold=0, metrics=result.metrics)],
        oos_metrics=result.metrics,
        pbo=value,
        deflated_sharpe=None,
        min_backtest_length_years=1.0,
        verdict="robust",
        thresholds={"pbo": 0.5},
    )
    rs.record_validation(run_id, report)
    (row,) = rs.read_validations(store)
    assert row["pbo"] == oracle
    assert row["deflated_sharpe"] is None


def test_validation_for_unknown_run_is_refused(store, result):
    from openbb_backtest import run_store as rs
    from openbb_backtest.models import ValidationReport

    rs.record_run(result)
    with pytest.raises(KeyError):
        rs.record_validation(
            "BT-missing",
            ValidationReport(
                method="wfo",
                folds=[],
                oos_metrics=result.metrics,
                pbo=None,
                deflated_sharpe=None,
                min_backtest_length_years=1.0,
                verdict="fragile",
                thresholds={},
            ),
        )


def test_readers_open_read_only(store, result):
    from openbb_backtest import run_store as rs

    rs.record_run(result)
    conn = rs.connect_ro(store)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM bt_runs")
    conn.close()


# ---------------------------------------------------------------------------
# Writers wired into the run and validate routes, plus retention (#1512)
# ---------------------------------------------------------------------------


def _run_route(monkeypatch, config=None):
    from openbb_backtest.routers import run_router

    monkeypatch.setattr(run_router, "_build_feed", lambda config, provider: _Feed())
    return asyncio.run(
        run_router.run(
            config or _config(), engine="vectorized", strategy_params=_PARAMS
        )
    ).results


def test_run_route_records_the_finished_run(store, monkeypatch):
    from openbb_backtest import run_store as rs

    result = _run_route(monkeypatch)
    (row,) = rs.read_runs(store)
    assert row["run_id"] == rs.run_id_for(result)
    curve = rs.read_equity(store, [row["run_id"]])[row["run_id"]]
    assert curve["equity"] == [str(p.equity) for p in result.equity_curve]


def test_validate_route_records_against_the_stored_run(store, monkeypatch):
    from openbb_backtest import run_store as rs

    result = _run_route(monkeypatch)
    wfo = _validate(monkeypatch, "wfo")
    cpcv = _validate(monkeypatch, "cpcv")
    rows = {r["method"]: r for r in rs.read_validations(store)}
    assert set(rows) == {"wfo", "cpcv"}
    for method, report in (("wfo", wfo), ("cpcv", cpcv)):
        assert rows[method]["run_id"] == rs.run_id_for(result)
        assert len(rows[method]["folds"]) == len(report.folds)
        assert rows[method]["verdict"] == str(report.verdict)


def test_validate_without_a_stored_run_records_nothing(store, monkeypatch, caplog):
    from openbb_backtest import run_store as rs

    with caplog.at_level("INFO", logger="openbb_backtest.run_store"):
        report = _validate(monkeypatch, "wfo")
    assert report.folds
    assert not store.exists() or rs.read_validations(store) == []
    assert any("no stored run" in r.getMessage() for r in caplog.records)


def test_store_failure_never_fails_the_run(tmp_path, monkeypatch, caplog):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("OPENBB_BACKTEST_RUN_STORE", str(blocker / "runs.sqlite"))
    with caplog.at_level("WARNING", logger="openbb_backtest.run_store"):
        result = _run_route(monkeypatch)
    assert result.equity_curve
    assert any("not recorded" in r.getMessage() for r in caplog.records)


def test_retention_keeps_only_the_newest_runs(store, result, monkeypatch):
    from datetime import datetime, timezone

    from openbb_backtest import run_store as rs

    monkeypatch.setenv("OPENBB_BACKTEST_RUN_STORE_MAX_RUNS", "2")
    ids = []
    for day in (1, 2, 3):
        cash = Decimal(100000 + day)
        variant = result.model_copy(
            update={"config": result.config.model_copy(update={"initial_cash": cash})}
        )
        when = datetime(2026, 1, day, tzinfo=timezone.utc)
        ids.append(rs.record_run(variant, now=when))
    report = _validate(monkeypatch, "wfo")
    rs.record_validation(ids[1], report)
    rs.record_run(
        result.model_copy(
            update={"config": result.config.model_copy(update={"initial_cash": 7})}
        ),
        now=datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    kept = [r["run_id"] for r in rs.read_runs(store)]
    assert ids[0] not in kept and ids[1] not in kept and ids[2] in kept
    assert len(kept) == 2
    with sqlite3.connect(store) as conn:
        for table in ("bt_equity", "bt_validations", "bt_folds"):
            orphans = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE run_id NOT IN"  # noqa: S608
                " (SELECT run_id FROM bt_runs)"
            ).fetchone()[0]
            assert orphans == 0, table
