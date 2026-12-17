"""Producer side of the source-lineage AI exclusion (#1559, FS-018, PRD 15.3).

Synthetic values only; the PM views run on patched store reads (no database).
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import (
    performance,
    rollup,
    widgets as pm_widgets,
)
from portfolio_utils.pm.rollup import Position

CANARY = 8675309.17
AS_OF = "2026-07-01"


def _agent_privacy():
    root = Path(__file__).resolve().parents[4]
    path = root / "deploy/docker/advisor-demo/advisor_demo/privacy.py"
    spec = importlib.util.spec_from_file_location("advisor_demo_privacy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wire_constants_match_the_agent():
    agent = _agent_privacy()
    for name in (
        "CLASSIFICATION_KEY",
        "PRIVATE_NO_MODEL",
        "TEXT_MARKER",
        "LINEAGE_KEY",
        "PRIVATE_SOURCES",
        "PRIVATE_WIDGET_PREFIXES",
    ):
        assert getattr(ai_privacy, name) == getattr(agent, name), name


@pytest.mark.parametrize(
    "payload",
    [
        [{"value": CANARY}, {"value": 1.0}],
        {"total": CANARY},
        "**Growth** 8675309.17",
        CANARY,
        [],
    ],
    ids=["rows", "aggregate", "text", "scalar", "empty"],
)
def test_private_label_survives_every_payload_shape(payload):
    agent = _agent_privacy()
    labelled = ai_privacy.label(payload, ["positions", "snaptrade"])
    assert agent.carries_private(labelled)
    if isinstance(payload, list) and payload:
        assert all(
            r[ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL
            for r in labelled
        )


def test_public_lineage_leaves_payloads_unchanged():
    rows = [{"value": 1.0}]
    assert ai_privacy.label(rows, ["positions", "bank"]) is rows
    assert ai_privacy.classify(["positions", "bank"]) is None


def test_lineage_is_collected_only_inside_the_block():
    ai_privacy.observe(["snaptrade"])  # no block: ignored
    with ai_privacy.collect_lineage() as seen:
        ai_privacy.observe(["positions", "SnapTrade"])
    assert seen == {"positions", "snaptrade"}


@pytest.fixture
def store(monkeypatch):
    """Positions read from a patched store; ``source`` set per test."""
    sources: dict[str, str] = {"VTI": "positions", "ZQX": "positions"}

    def read_positions(_target, _as_of):
        return "2026-06-30", [
            Position("Brokerage (****0001)", sym, val, 1, "2026-06-30", src)
            for (sym, src), val in zip(sources.items(), (1000.0, CANARY))
        ]

    monkeypatch.setattr(rollup, "_resolve_household", lambda *_a: "")
    monkeypatch.setattr(rollup, "read_positions", read_positions)
    monkeypatch.setattr(performance, "read_positions", read_positions)
    monkeypatch.setattr(rollup, "_bank_positions", lambda *_a: [])
    return sources


VIEWS = ["kpis", "buckets", "holdings_by_bucket", "bucket_detail", "rollup"]


@pytest.mark.parametrize("view", VIEWS + ["target_drift", "goals"])
def test_pm_views_over_a_private_source_are_labelled(store, view):
    """A mixed-source aggregate (public VTI + private ZQX) is private."""
    store["ZQX"] = "snaptrade"
    out = pm_widgets.render(None, view, {"as_of": AS_OF, "bucket": "Unassigned"})
    assert _agent_privacy().carries_private(out), view


@pytest.mark.parametrize("view", VIEWS)
def test_pm_views_over_public_sources_are_unchanged(store, view):
    out = pm_widgets.render(None, view, {"as_of": AS_OF, "bucket": "Unassigned"})
    assert "private_no_model" not in json.dumps(out, default=str), view


def test_manifest_disables_retrieval_for_private_widgets():
    spec = {"name": "x", "endpoint": "x"}
    manifest = {
        "snaptrade_positions": dict(spec),
        "pdp_accounts": dict(spec),
        "pm_bk_list": dict(spec),
    }
    ai_privacy.apply_manifest_controls(manifest)
    assert manifest["snaptrade_positions"]["disableRetrievalForCopilot"] is True
    assert manifest["pdp_accounts"]["disableRetrievalForCopilot"] is True
    assert "disableRetrievalForCopilot" not in manifest["pm_bk_list"]
    derived = {"pm_bk_list": dict(spec)}
    ai_privacy.apply_manifest_controls(derived, lineage=["openbb_portfolio"])
    assert derived["pm_bk_list"]["disableRetrievalForCopilot"] is True


def test_served_manifest_applies_the_controls(monkeypatch):
    monkeypatch.setattr(pm_widgets, "PM_LINEAGE", ("openbb_portfolio",))
    served = widgets_manifest()
    pm_ids = set(pm_widgets.widgets_manifest_entries())
    assert pm_ids and all(served[w]["disableRetrievalForCopilot"] for w in pm_ids)


def test_served_manifest_today_keeps_legacy_widgets_retrievable():
    served = widgets_manifest()
    assert served["import_preview"]["disableRetrievalForCopilot"] is True
    assert not served["pm_bk_list"].get("disableRetrievalForCopilot")


# -- fail-closed lineage (PR #1590 review) ---------------------------------------
class _Store:
    """A fake store for the returns view: one snapshot date, no activity."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    def query(self, sql, _params=()):
        self.sql.append(sql)
        if "snapshot_date" in sql and "DISTINCT" in sql:
            return [("Brokerage (****0001)", "2026-06-30")]
        return []


def _screened(out, wid="pm_returns"):
    allowed, excluded = _agent_privacy().screen([{"widget_id": wid, "data": out}])
    return allowed, excluded


@pytest.fixture
def snapshot_store(monkeypatch, store):
    """Positions at ``AS_OF`` are public; the dated snapshots are private."""

    def read_positions(_target, as_of):
        src = "positions" if as_of == AS_OF else "snaptrade"
        return as_of, [
            Position("Brokerage (****0001)", "ZQX", CANARY, 1, as_of, src),
        ]

    monkeypatch.setattr(rollup, "read_positions", read_positions)
    monkeypatch.setattr(performance, "read_positions", read_positions)
    monkeypatch.setattr(performance, "prices_from_env", lambda: None)
    return store


def test_performance_records_its_own_store_reads(store, monkeypatch):
    monkeypatch.setattr(performance, "prices_from_env", lambda: None)
    with ai_privacy.collect_lineage() as seen:
        performance.render(_Store(), "returns", {"as_of": AS_OF, "period": "ytd"})
    assert {"positions", "activity"} <= seen


def test_returns_over_private_snapshots_are_excluded(snapshot_store):
    out = pm_widgets.render(_Store(), "returns", {"as_of": AS_OF, "period": "ytd"})
    allowed, excluded = _screened(out)
    assert not allowed and excluded == ["pm_returns"]


def test_returns_over_public_sources_reach_the_model(store, monkeypatch):
    monkeypatch.setattr(performance, "prices_from_env", lambda: None)
    out = pm_widgets.render(_Store(), "returns", {"as_of": AS_OF, "period": "ytd"})
    allowed, excluded = _screened(out)
    assert allowed and not excluded


@pytest.mark.parametrize("view", VIEWS)
def test_today_pm_views_reach_the_model(store, view):
    out = pm_widgets.render(None, view, {"as_of": AS_OF, "bucket": "Unassigned"})
    allowed, excluded = _screened(out, "pm_" + view)
    assert allowed and not excluded, view


def test_empty_household_is_still_known_lineage(store):
    store.clear()
    out = pm_widgets.render(None, "rollup", {"as_of": AS_OF})
    assert _screened(out)[0]


@pytest.mark.parametrize("lineage", [[], ["mystery_table"], ["positions", "x"]])
def test_view_with_unknown_lineage_is_excluded(monkeypatch, lineage):
    def unrecorded(_target, _view, _params):
        ai_privacy.observe(lineage)
        return [{"value": CANARY}]

    monkeypatch.setattr(pm_widgets, "_render", unrecorded)
    out = pm_widgets.render(None, "rollup", {"as_of": AS_OF})
    allowed, excluded = _screened(out)
    assert not allowed and excluded == ["pm_returns"]
