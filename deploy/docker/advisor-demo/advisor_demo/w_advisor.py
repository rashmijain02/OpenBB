"""Widgets for the curated Personal Financial Advisor app.

The Context & Trust Bar reads its counters from the real backends (#1535,
see :mod:`.trust`); the remaining mocks here are synthetic.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from typing import Any

from . import data, settings_status, trust
from .registry import (
    CTX_SYM,
    Params,
    col,
    hidden,
    household_name,
    widget,
)


# --- global chrome -------------------------------------------------------
@widget(
    "adv_context_bar",
    "Context & Trust Bar",
    "markdown",
    40,
    3,
    sub="Chrome",
    params=CTX_SYM,
    desc="Always-visible household, account scope, as-of date, scenario, coverage, "
    "freshness and reviewed-state badges. Set the context once in the app's "
    "context header; every linked widget follows. It carries every header value "
    "(symbol included, hidden), so the assistant reads the shared context here.",
)
def context_bar(p: Params) -> str:
    scen = data.SCENARIOS.get(p["scenario"], p["scenario"])
    hypo = "" if p["scenario"] == "baseline" else " · ⚠️ **HYPOTHETICAL**"
    mask = " · 🙈 amounts hidden" if hidden(p) else ""
    found = trust.counters(p)
    return (
        f"**{household_name(p)}** · Accounts: {data.ACCOUNT_SCOPES.get(p['account_scope'])}"
        f" · **As of {p['as_of']}** · Scenario: {scen}{hypo} · Symbol: {p['symbol']}"
        f"{mask}  \n"
        f"Coverage: {found['Coverage']} · Freshness: {found['Freshness']} · "
        f"Reviewed: {found['Reviewed']} · Route: {found['Route']}"
    )


# --- Tax & Retirement ----------------------------------------------------
# adv_tax_kpis, adv_tax_compare, adv_tax_missing, adv_tax_brackets,
# adv_tax_payments and adv_tax_contrib are real since #1505 (AC-14): served
# by the import-wizard backend from the owner tax inputs (apps.REAL).


# --- Plans & Goals -------------------------------------------------------
# adv_plan_goals, adv_plan_goal_chart and adv_plan_retirement are real since
# #1504 (AC-13): Document Import backend, /advisor/goals, /advisor/goal_progress
# and /advisor/retirement_projection.


# adv_plan_drift is real since #1501 (AC-10): Document Import backend,
# /advisor/target_drift.


# adv_plan_vesting is real since #1495 (AC-04): served by the import-wizard
# backend from the imported stock-plan export (apps.REAL).


# --- Reports -------------------------------------------------------------
# The four report widgets are real since #1516 (AC-25): adv_rep_list and
# adv_rep_manifest (part a), adv_rep_preview and adv_rep_approvals (part b),
# served by the import-wizard backend (apps.REAL).


# Settings & Health, real (#1515 AC-24): read-only stack status served at
# /ops/settings/*; secrets are reported as present or absent only.
STATUS_COLS = [col("state", "State"), col("reason", "Reason")]


@widget(
    "adv_set_access",
    "Access",
    "table",
    20,
    9,
    params=(),
    sub="Settings & Health",
    desc="Which connection tokens and keys are configured (yes/no, never the "
    "values) and whether each backend rejects anonymous calls.",
    columns=[
        col("connection", "Connection"),
        col("token", "Token configured"),
        col("anonymous", "Anonymous calls"),
        *STATUS_COLS,
    ],
    extra={"endpoint": "ops/settings/access"},
)
def set_access(_: Params) -> list[dict[str, Any]]:
    return settings_status.section("access")


@widget(
    "adv_set_models",
    "Model Routing",
    "table",
    20,
    9,
    params=(),
    sub="Settings & Health",
    desc="The LiteLLM model alias the sidebar agent uses and whether the "
    "proxy is reachable through the relay. Fails closed: no other route.",
    columns=[
        col("task", "Task"),
        col("route", "Model alias"),
        col("mode", "Mode"),
        col("proxy", "Proxy"),
        col("key", "Key configured"),
        col("fallback", "Fallback"),
        *STATUS_COLS,
    ],
    extra={"endpoint": "ops/settings/models"},
)
def set_models(_: Params) -> list[dict[str, Any]]:
    return settings_status.section("models")


@widget(
    "adv_set_backup",
    "Recovery & Backup",
    "table",
    20,
    8,
    params=(),
    sub="Settings & Health",
    desc="Last successful stack snapshot and restore drill, from backup.sh's "
    "status log; unknown when no status has been recorded.",
    columns=[
        col("target", "Target"),
        col("last", "Last success"),
        col("location", "Location"),
        *STATUS_COLS,
    ],
    extra={"endpoint": "ops/settings/backup"},
)
def set_backup(_: Params) -> list[dict[str, Any]]:
    return settings_status.section("backup")
