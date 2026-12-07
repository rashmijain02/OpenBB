"""Portfolio Manager app widgets (synthetic MOCKs for views nobody has built).

The bucket rollups are real now (served from ``pm/rollup.py``). The Trading
Accounts widgets left here are walled off: they never take ``group_by`` and never offer an order control
(the Live IBKR views are a read-only mirror).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from typing import Any

from .registry import (
    CTX,
    Params,
    amt,
    col,
    metric,
    money,
    widget,
)

SUB = "Portfolio Manager"
SUB_TR = "Portfolio Manager · Trading Accounts (walled off)"

# === Overview ================================================================
# Real since #1500 (AC-09): pm_ov_kpis, pm_ov_sunburst and pm_ov_groups are
# served from the bucket rollup engine by the Document Import backend (/pm/*).


# pm_ov_drift is real since #1501 (AC-10): Document Import backend, /pm/drift.


# pm_ov_actions is real since #1507 (AC-16): Document Import backend,
# /pm/next_actions.


# === Buckets =================================================================
# Real since #1500 (AC-09): pm_bk_list, pm_bk_detail, pm_bk_holdings and
# pm_bk_tags (Document Import backend, /pm/*).
# pm_bk_fan is real since #1504 (AC-13): Document Import backend, /pm/goal_fan.


# pm_bk_location is real since #1501 (AC-10): /pm/asset_location.


# === Profiles & Models ======================================================
# Real since #1493 (AC-02): pm_pr_profiles, pm_pr_assign, pm_pr_compare,
# pm_pr_models, pm_pr_people and pm_bk_sleeves are served from the owner
# configuration store by the Document Import backend (/pm/config/*).


# === Allocation & Drift ======================================================
# Real since #1501 (AC-10): pm_al_matrix (/pm/allocation_matrix) and
# pm_al_bands (/pm/drift_bands), Document Import backend.


# pm_al_rebal is real since #1507 (AC-16): /pm/rebalance_preview, preview only.


# === Risk & Analytics ========================================================
# pm_rk_corr, pm_rk_dd, pm_rk_factor and pm_rk_stress are real since #1503
# (AC-12): Document Import backend, /pm/risk_correlation, /pm/risk_drawdown,
# /pm/risk_factors and /pm/risk_stress.


# pm_rk_mc is real since #1504 (AC-13): Document Import backend,
# /pm/goal_success.


# === Performance & Attribution ===============================================
# pm_pf_twr and pm_pf_bench are real since #1502 (AC-11): TWR/MWR and the
# benchmark per group, served by the import-wizard backend (/pm/returns and
# /pm/benchmark) from positions snapshots and Fidelity history (apps.REAL).


# pm_pf_income is real since #1495 (AC-04): served by the import-wizard
# backend from imported Fidelity account history (apps.REAL).


# === Tax Lots & Harvesting ===================================================
# pm_tx_kpis and pm_tx_tlh are real since #1506 (AC-15): served by the
# import-wizard backend from imported lots, realized gains and activity plus
# the owner's gains budget and TLH map (apps.REAL).


# === Trading Accounts (walled off) ===========================================
@widget(
    "pm_tr_guard",
    "TRADING ACCOUNTS: walled off",
    "markdown",
    40,
    5,
    params=CTX,
    sub=SUB_TR,
    desc="Policy banner for the walled-off Trading Accounts tab.",
)
def pm_tr_guard(_: Params) -> str:
    return (
        "## 🧱 TRADING ACCOUNTS · WALLED OFF\n"
        "These accounts are **excluded from every bucket, drift and rebalancing "
        "view** above. **Paper**: simulated orders, each batch needs your approval. "
        "**Live IBKR**: a **read-only mirror** (positions, open orders, executions); "
        "there is no order ticket and no live order routing anywhere in this "
        "Workspace."
    )


@widget(
    "pm_tr_ibkr_kpis",
    "Live IBKR Mirror (read-only)",
    "metric",
    40,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Read-only mirror of the live IBKR account: net liquidation, cash, "
    "positions and last sync.",
)
def pm_tr_ibkr_kpis(p: Params) -> list[dict[str, Any]]:
    return [
        metric("Net liquidation", money(48_250, p)),
        metric("Cash", money(12_400, p)),
        metric("Positions", 4),
        metric("Last sync", "2026-11-30 16:05 ET"),
        metric("Mode", "READ-ONLY"),
    ]


@widget(
    "pm_tr_ibkr_pos",
    "Live IBKR Positions (read-only)",
    "table",
    40,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Positions mirrored from IBKR. Read-only.",
    columns=[
        col("symbol", "Symbol"),
        col("qty", "Qty", "num"),
        col("avg_cost", "Avg cost", "num"),
        col("market_value", "Market value", "money"),
        col("upnl", "Unrealized P&L", "money"),
    ],
)
def pm_tr_ibkr_pos(p: Params) -> list[dict[str, Any]]:
    rows = [("JPM", 40, 250.1, 10_756, 752), ("XOM", 60, 118.4, 6_756, -348)]
    rows += [("MSFT", 20, 470.2, 9_566, 162), ("NVDA", 50, 176.0, 9_105, 305)]
    return [
        {
            "symbol": s,
            "qty": q,
            "avg_cost": c,
            "market_value": amt(v, p),
            "upnl": amt(u, p),
        }
        for s, q, c, v, u in rows
    ]


@widget(
    "pm_tr_ibkr_orders",
    "Live IBKR Open Orders (view only)",
    "table",
    20,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Open orders as IBKR reports them. View only: no cancel, modify or submit.",
    columns=[
        col("order", "Order"),
        col("symbol", "Symbol"),
        col("side", "Side"),
        col("qty", "Qty", "num"),
        col("type", "Type"),
        col("status", "Status"),
    ],
)
def pm_tr_ibkr_orders(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "order": "IB-0001",
            "symbol": "XOM",
            "side": "SELL",
            "qty": 60,
            "type": "STP 109.50",
            "status": "Submitted (at broker)",
        }
    ]


@widget(
    "pm_tr_ibkr_exec",
    "Live IBKR Executions (read-only)",
    "table",
    20,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Recent executions as IBKR reports them.",
    columns=[
        col("time", "Time"),
        col("symbol", "Symbol"),
        col("side", "Side"),
        col("qty", "Qty", "num"),
        col("price", "Price", "num"),
    ],
)
def pm_tr_ibkr_exec(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "time": "2026-11-28 10:14",
            "symbol": "NVDA",
            "side": "BUY",
            "qty": 50,
            "price": 176.0,
        },
        {
            "time": "2026-11-26 15:41",
            "symbol": "MSFT",
            "side": "BUY",
            "qty": 20,
            "price": 470.2,
        },
    ]
