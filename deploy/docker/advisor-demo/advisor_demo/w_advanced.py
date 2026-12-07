"""Widgets for the Advanced / Research apps (synthetic)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from typing import Any

from . import settings_status
from .registry import Params, col, widget

ADV = ("household_id", "as_of")
# tt_votes is real since #1509 (AC-18): Portfolio Intelligence backend,
# /tt/watchlist/votes (per-indicator votes from the watchlist snapshot).


# tt_batches is real since #1510 (AC-19): Portfolio Intelligence backend,
# /tt/batches (state only; batches are approved in the gated paper flow).


# id_snapshot is real since #1511 (AC-20): the OpenBB Platform widget
# equity_market_snapshots_fmp_cached_obb.


# id_alerts_mgr is real since #1511 (AC-20): Portfolio Intelligence backend,
# /tt/intraday/alerts (paper session journal, read only).


# id_positions is real since #1511 (AC-20): Portfolio Intelligence backend,
# /tt/intraday/positions (paper session journal, read only).


# id_risk_gates is real since #1511 (AC-20): Portfolio Intelligence backend,
# /tt/intraday/gates (paper session journal, read only).


# id_sector_counts is real since #1511 (AC-20): Portfolio Intelligence backend,
# /tt/intraday/sectors (paper session journal, read only).


# id_replay is real since #1511 (AC-20): the platform widget
# techtrade_replay_custom_obb (journal replay, read only).


# id_eod is real since #1511 (AC-20): Portfolio Intelligence backend,
# /tt/intraday/eod (paper session journal, read only).


# === Backtesting & Validation ===============================================
# bt_runs, bt_equity, bt_walkforward, bt_cpcv and bt_verdicts are real since
# #1512 (AC-21): read-only views of the backtest run store on the Portfolio
# Intelligence backend (/pi/backtest/lab/*), placed by apps.py.

# bt_regime is real since #1508: the OpenBB Platform regime history
# (regime_history_fmp_cached_obb), placed by apps.py.


@widget(
    "bt_nautilus",
    "Analysis → Nautilus Inputs (awaiting #1355)",
    "markdown",
    16,
    9,
    params=ADV,
    sub="Backtesting",
    desc="MOCK, awaiting #1355 (HFP Nautilus track): strategy inputs handed "
    "from analysis to Nautilus.",
)
def bt_nautilus(_: Params) -> str:
    return (
        "#### 🚧 Analysis → Nautilus strategy inputs\n"
        "| Input | Source | State |\n|---|---|---|\n"
        "| Universe | P7 ACCUMULATE list | ready (5 symbols) |\n"
        "| Entry/stop levels | P7 verdict | ready |\n"
        "| Position sizing | risk budget 0.75% | ready |\n"
        "| Regime filter | regime widget | draft |\n\n"
        "_MOCK, awaiting #1355: the Nautilus handoff is built by the HFP program._"
    )


# === Data & Operations ======================================================
@widget(
    "ops_feedback",
    "Feedback Inbox",
    "table",
    40,
    8,
    params=(),
    sub="Data & Ops",
    desc="Open and recent SitePing feedback issues from the local Gitea "
    "(#1490): title, labels, state and created date only.",
    columns=[
        col("title", "Title"),
        col("labels", "Labels"),
        col("state", "State"),
        col("created", "Created", "date"),
        col("reason", "Reason"),
    ],
    extra={"endpoint": "ops/settings/feedback"},
)
def ops_feedback(_: Params) -> list[dict[str, Any]]:
    return settings_status.section("feedback")
