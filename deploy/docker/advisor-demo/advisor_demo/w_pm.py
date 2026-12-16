"""Portfolio Manager app widgets (synthetic MOCKs for views nobody has built).

The bucket rollups are real now (served from ``pm/rollup.py``). The Trading
Accounts widgets left here are walled off: they never take ``group_by`` and never offer an order control
(the IBKR views are a read-only mirror, not connected).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from typing import Any

from .registry import (
    CTX,
    Params,
    col,
    metric,
    unavailable,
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
        "**IBKR**: a **read-only mirror**, not connected yet (#1517); "
        "there is no order ticket and no live order routing anywhere in this "
        "Workspace."
    )


IBKR_REASON = "IBKR not connected (see #1517)"
IBKR_TITLE = "IBKR mirror (not connected)"
_STATUS_COLS = [col("state", "Status"), col("reason", "Reason")]


@widget(
    "pm_tr_ibkr_kpis",
    IBKR_TITLE,
    "metric",
    40,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Read-only IBKR mirror, not connected (#1517): no balances, positions "
    "or sync time are shown.",
)
def pm_tr_ibkr_kpis(_: Params) -> list[dict[str, Any]]:
    return [metric("IBKR mirror", "unavailable", IBKR_REASON)]


@widget(
    "pm_tr_ibkr_pos",
    f"{IBKR_TITLE} · Positions",
    "table",
    40,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Read-only IBKR positions, not connected (#1517): no rows.",
    columns=_STATUS_COLS,
)
def pm_tr_ibkr_pos(_: Params) -> list[dict[str, Any]]:
    return unavailable(IBKR_REASON)


@widget(
    "pm_tr_ibkr_orders",
    f"{IBKR_TITLE} · Open orders",
    "table",
    20,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Read-only IBKR open orders, not connected (#1517): no rows. View "
    "only: no cancel, modify or submit.",
    columns=_STATUS_COLS,
)
def pm_tr_ibkr_orders(_: Params) -> list[dict[str, Any]]:
    return unavailable(IBKR_REASON)


@widget(
    "pm_tr_ibkr_exec",
    f"{IBKR_TITLE} · Executions",
    "table",
    20,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Read-only IBKR executions, not connected (#1517): no rows.",
    columns=_STATUS_COLS,
)
def pm_tr_ibkr_exec(_: Params) -> list[dict[str, Any]]:
    return unavailable(IBKR_REASON)
