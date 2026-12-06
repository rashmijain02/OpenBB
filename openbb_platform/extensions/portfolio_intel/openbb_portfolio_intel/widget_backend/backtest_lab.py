"""Backtest lab: read-only views of stored backtest runs (#1512, AC-21).

Five token-gated GET routes over the persisted run store
(:mod:`openbb_backtest.run_store`, a SQLite file in the data volume). They
read only: no route here starts, queues or re-runs a backtest. Runs are
recorded by the backtest ``run`` and ``validate`` routes and the backtest job
(``python -m openbb_backtest.run_store_job``).

* ``/pi/backtest/lab/runs`` (``bt_runs``): runs with strategy, period, price
  basis (#1385) and metrics.
* ``/pi/backtest/lab/equity`` (``bt_equity``): equity curves, growth of 1.
* ``/pi/backtest/lab/walkforward`` (``bt_walkforward``): IS vs OOS Sharpe per
  walk-forward window; an IS Sharpe that was not recorded stays unknown.
* ``/pi/backtest/lab/cpcv`` (``bt_cpcv``): CPCV split, fold count against
  ``C(n, k)``, paths and the OOS Sharpe spread.
* ``/pi/backtest/lab/verdicts`` (``bt_verdicts``): PBO, deflated Sharpe and
  the verdict with pass/fail per validation.

Unknown, unavailable and zero stay distinct; nothing is invented. Logs carry
counts only.
"""

from __future__ import annotations

import hmac
import importlib
import logging
import math
import re
import sqlite3
import statistics
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from openbb_portfolio_intel.widget_backend import (
    _shared,
    provenance as pv,
)
from openbb_portfolio_intel.widget_backend._app import app
from openbb_portfolio_intel.widget_backend.overview_charts import (
    Figure,
    finish,
    unavailable_figure,
)
from openbb_portfolio_intel.widget_backend.provenance import DataState, mark, widget
from openbb_portfolio_intel.widget_backend.terminal_charts import (
    ChartContext,
    Rows,
    plotly_chart,
)

logger = logging.getLogger(__name__)

SOURCE = "backtest-run-store"
FORBIDDEN_DETAIL = "the backtest lab requires an authorized connection"
BLOCKED_REASON = "blocked: the server has no token configured"
NO_STORE = "no backtest run store on this server (no runs recorded yet)"
NO_DEMO = "Backtest lab widgets read stored runs only; no sample data"
MAX_RUNS = 50
MAX_CURVES = 5
_RUN_ID = re.compile(r"^BT-[0-9a-f]{10}$")


def authorized(request: Request) -> bool:
    """Return True for the configured bearer token; False when none is set.

    Raises 403 when a token is configured and the request lacks it or
    carries a different one. Compared in constant time; never logged.
    """
    expected = _shared._AUTH_TOKEN  # pylint: disable=protected-access
    if not expected:
        return False
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied:
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    return True


def _run_id(value: str) -> str:
    value = value.strip()
    if value and not _RUN_ID.match(value):
        raise HTTPException(status_code=400, detail="run_id must look like BT-<hex10>")
    return value


def _store() -> tuple[Any, Path] | None:
    """Return (run_store module, path) when a store exists, else ``None``."""
    try:  # optional dependency: the image installs the backtest extension
        run_store: Any = importlib.import_module("openbb_backtest.run_store")
    except ImportError:
        return None
    path = run_store.store_path()
    return (run_store, path) if path.is_file() else None


def _open(
    request: Request, what: str, run_id: str | None = None
) -> tuple[Any, Path] | str:
    """Gate, check ``run_id`` and locate the store; else mark and return why.

    The token gate runs before any input check, so an unauthorized caller
    learns nothing about the parameters (403 before 400).
    """
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return BLOCKED_REASON
    if run_id is not None:
        _run_id(run_id)
    found = _store()
    if found is None:
        mark(DataState.UNAVAILABLE, NO_STORE, source=SOURCE)
        return NO_STORE
    logger.debug("backtest-lab: reading %s", what)
    return found


def _read(found: tuple[Any, Path], reader: str, *args: Any) -> Any:
    """Call ``run_store.<reader>(path, *args)``; mark unavailable on a bad store."""
    store, path = found
    try:
        return getattr(store, reader)(path, *args)
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("backtest-lab: store unreadable (%s)", type(exc).__name__)
        mark(
            DataState.UNAVAILABLE, "the backtest run store is unreadable", source=SOURCE
        )
        return None


def _expected_folds(n_groups: int | None, n_test_groups: int | None) -> int | None:
    """``C(n, k)`` CPCV folds, or ``None`` when the split was not recorded."""
    if n_groups is None or n_test_groups is None:
        return None
    return math.comb(int(n_groups), int(n_test_groups))


def _status_row(columns: tuple[str, ...], state: str) -> list[dict[str, Any]]:
    """One marker row for an empty table (loud-empty rule; no invented 0)."""
    row: dict[str, Any] = dict.fromkeys(columns)
    row["state"] = state
    return [row]


def _empty(reason: str) -> None:
    """Mark an existing but empty store unavailable, never an empty success."""
    mark(DataState.UNAVAILABLE, reason, source=SOURCE)
    logger.info("backtest-lab: rows=0 (%s)", reason)


def _live(count: int, what: str) -> None:
    mark(DataState.LIVE, "backtest run store", source=SOURCE, as_of=pv.now_iso())
    logger.info("backtest-lab: %s rows=%d", what, count)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

RUN_COLUMNS = (
    "run_id",
    "strategy",
    "review",
    "backend",
    "period",
    "symbols",
    "price_basis",
    "cagr",
    "vol",
    "mdd",
    "sharpe",
    "recorded_at",
    "state",
)


@app.get("/pi/backtest/lab/runs")
@widget("table")
def bt_runs(request: Request) -> list[dict[str, Any]]:
    """Return stored runs with period, price basis and metrics (``bt_runs``)."""
    found = _open(request, "runs")
    if isinstance(found, str):
        return _status_row(RUN_COLUMNS, found)
    rows = _read(found, "read_runs", MAX_RUNS)
    if rows is None:
        return _status_row(RUN_COLUMNS, "unavailable")
    _live(len(rows), "runs")
    if not rows:
        return _status_row(RUN_COLUMNS, "no backtest runs recorded yet")
    return [{**row, "state": "stored"} for row in rows]


# ---------------------------------------------------------------------------
# Equity curves
# ---------------------------------------------------------------------------


def equity_figure(rows: Rows, ctx: ChartContext) -> Figure:
    """Growth of 1 per run; the legend names each run's price basis."""
    rows = [r for r in rows if isinstance(r.get("growth"), int | float)]
    if ctx.provenance.state is DataState.UNAVAILABLE or not rows:
        return unavailable_figure(ctx.provenance, "stored equity curves")
    by_run: dict[str, list[Any]] = {}
    for row in rows:
        by_run.setdefault(str(row["run_id"]), []).append(row)
    traces = [
        {
            "type": "scatter",
            "mode": "lines",
            "name": f"{run} ({points[0]['price_basis']} prices)",
            "x": [p["date"] for p in points],
            "y": [p["growth"] for p in points],
            "hovertemplate": "%{x}<br>Growth of 1: %{y:.4f}<extra></extra>",
        }
        for run, points in by_run.items()
    ]
    return finish(
        traces,
        ctx.provenance,
        xaxis={"title": {"text": "Date"}},
        yaxis={"title": {"text": "Growth of 1"}},
    )


@app.get("/pi/backtest/lab/equity")
@plotly_chart(equity_figure, demo=NO_DEMO)
def bt_equity(request: Request, run_id: str = "") -> list[dict[str, Any]]:
    """Return stored equity curves as growth of 1 (``bt_equity``)."""
    found = _open(request, "equity", run_id)
    if isinstance(found, str):
        return []
    wanted = _run_id(run_id)
    ids = [wanted] if wanted else None
    if ids is None:
        runs = _read(found, "read_runs", MAX_CURVES)
        if runs is None:
            return []
        ids = [r["run_id"] for r in runs]
    curves = _read(found, "read_equity", ids)
    if curves is None:
        return []
    out: list[dict[str, Any]] = []
    for rid, curve in curves.items():
        values = [float(v) for v in curve["equity"]]
        if not values or values[0] <= 0:
            continue
        out.extend(
            {
                "run_id": rid,
                "date": day,
                "equity": value,
                "growth": value / values[0],
                "price_basis": curve["price_basis"],
            }
            for day, value in zip(curve["dates"], values)
        )
    if not out:
        _empty("no backtest runs recorded yet")
        return []
    _live(len(out), "equity points")
    return out


# ---------------------------------------------------------------------------
# Walk-forward windows
# ---------------------------------------------------------------------------


def walkforward_figure(rows: Rows, ctx: ChartContext) -> Figure:
    """IS vs OOS Sharpe per window; an unknown IS bar is left out, not 0."""
    rows = [r for r in rows if isinstance(r.get("oos_sharpe"), int | float)]
    if ctx.provenance.state is DataState.UNAVAILABLE or not rows:
        return unavailable_figure(ctx.provenance, "stored walk-forward folds")
    x = [f"{r['run_id']} W{int(r['fold']) + 1}" for r in rows]
    traces = [
        {
            "type": "bar",
            "name": "IS Sharpe",
            "x": x,
            "y": [r.get("is_sharpe") for r in rows],
        },
        {
            "type": "bar",
            "name": "OOS Sharpe",
            "x": x,
            "y": [r["oos_sharpe"] for r in rows],
        },
    ]
    return finish(
        traces,
        ctx.provenance,
        barmode="group",
        xaxis={"type": "category", "title": {"text": "Window"}},
        yaxis={"title": {"text": "Sharpe"}, "zeroline": True},
    )


@app.get("/pi/backtest/lab/walkforward")
@plotly_chart(walkforward_figure, demo=NO_DEMO)
def bt_walkforward(request: Request, run_id: str = "") -> list[dict[str, Any]]:
    """Walk-forward IS vs OOS Sharpe per window (``bt_walkforward``)."""
    found = _open(request, "walkforward", run_id)
    if isinstance(found, str):
        return []
    wanted = _run_id(run_id)
    validations = _read(found, "read_validations", "wfo")
    if validations is None:
        return []
    chosen = [v for v in validations if not wanted or v["run_id"] == wanted][:1]
    out = [
        {
            "run_id": v["run_id"],
            "strategy": v["strategy"],
            "fold": f["fold"],
            "is_sharpe": f["is_sharpe"],
            "is_state": "stored" if f["is_sharpe"] is not None else "unknown",
            "oos_sharpe": f["oos_sharpe"],
        }
        for v in chosen
        for f in v["folds"]
    ]
    if not out:
        _empty("no walk-forward validations recorded yet")
        return []
    _live(len(out), "walkforward folds")
    return out


# ---------------------------------------------------------------------------
# CPCV
# ---------------------------------------------------------------------------

CPCV_COLUMNS = (
    "run_id",
    "strategy",
    "groups",
    "test_groups",
    "folds",
    "expected_folds",
    "fold_check",
    "paths",
    "median_oos_sharpe",
    "p5_oos_sharpe",
    "embargo",
    "state",
)


def _p5(values: list[float]) -> float | None:
    if len(values) < 2:
        return values[0] if values else None
    return statistics.quantiles(values, n=20, method="inclusive")[0]


@app.get("/pi/backtest/lab/cpcv")
@widget("table")
def bt_cpcv(request: Request) -> list[dict[str, Any]]:
    """CPCV split, fold count against C(n, k) and the OOS Sharpe spread."""
    found = _open(request, "cpcv")
    if isinstance(found, str):
        return _status_row(CPCV_COLUMNS, found)
    validations = _read(found, "read_validations", "cpcv")
    if validations is None:
        return _status_row(CPCV_COLUMNS, "unavailable")
    _live(len(validations), "cpcv validations")
    if not validations:
        return _status_row(CPCV_COLUMNS, "no CPCV validations recorded yet")
    out = []
    for v in validations:
        sharpes = [f["oos_sharpe"] for f in v["folds"] if f["oos_sharpe"] is not None]
        expected = _expected_folds(v["n_groups"], v["n_test_groups"])
        paths = {f["path_id"] for f in v["folds"] if f["path_id"] is not None}
        if expected is None:
            check = "unknown (split not recorded)"
        elif expected == len(v["folds"]):
            check = f"ok: C({v['n_groups']},{v['n_test_groups']}) = {expected}"
        else:
            check = f"mismatch: {len(v['folds'])} folds, C(n,k) = {expected}"
        out.append(
            {
                "run_id": v["run_id"],
                "strategy": v["strategy"],
                "groups": v["n_groups"],
                "test_groups": v["n_test_groups"],
                "folds": len(v["folds"]),
                "expected_folds": expected,
                "fold_check": check,
                "paths": len(paths) if paths else None,
                "median_oos_sharpe": statistics.median(sharpes) if sharpes else None,
                "p5_oos_sharpe": _p5(sharpes),
                "embargo": v["embargo"],
                "state": "stored",
            }
        )
    return out


# ---------------------------------------------------------------------------
# PBO / DSR verdicts
# ---------------------------------------------------------------------------

VERDICT_COLUMNS = (
    "run_id",
    "strategy",
    "method",
    "pbo",
    "deflated_sharpe",
    "oos_sharpe",
    "verdict",
    "result",
    "note",
    "state",
)


@app.get("/pi/backtest/lab/verdicts")
@widget("table")
def bt_verdicts(request: Request) -> list[dict[str, Any]]:
    """PBO, deflated Sharpe and the verdict per stored validation."""
    found = _open(request, "verdicts")
    if isinstance(found, str):
        return _status_row(VERDICT_COLUMNS, found)
    validations = _read(found, "read_validations")
    if validations is None:
        return _status_row(VERDICT_COLUMNS, "unavailable")
    _live(len(validations), "verdicts")
    if not validations:
        return _status_row(VERDICT_COLUMNS, "no validations recorded yet")
    out = []
    for v in validations:
        notes = []
        if v["pbo"] is None:
            notes.append("PBO undefined")
        if v["deflated_sharpe"] is None:
            notes.append(v["dsr_undefined_reason"] or "DSR undefined")
        out.append(
            {
                "run_id": v["run_id"],
                "strategy": v["strategy"],
                "method": v["method"],
                "pbo": v["pbo"],
                "deflated_sharpe": v["deflated_sharpe"],
                "oos_sharpe": v["oos_sharpe"],
                "verdict": v["verdict"],
                "result": "PASS" if v["verdict"] == "robust" else "FAIL",
                "note": "; ".join(notes) or None,
                "state": "stored",
            }
        )
    return out
