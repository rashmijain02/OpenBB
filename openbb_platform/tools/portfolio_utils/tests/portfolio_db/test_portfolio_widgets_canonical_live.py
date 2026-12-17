"""Opt-in live test: portfolio_* canonical widget SQL on the real DDL (#1624).

Same gating and throwaway-server rules as ``test_advisor_canonical_live.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306). The reader connects as
a user holding only ``pdp_reader`` with the emitted grants; the compat views run
as their locked definer. All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: S101,D103,F401,F811

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

import pytest
from portfolio_utils.import_wizard.publish import SqlTarget
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.portfolio_db.publish import snapshots as sp

from .test_ddl_live_smoke import _offline, applied, schemas, smoke
from .test_snapshot_publisher_live import NULL, T0, World, cand, pos, world

pytestmark = pytest.mark.integration
portfolio_canonical = pytest.importorskip("openbb_portfolio.canonical")

NOW = datetime(2026, 12, 2, 12, 0, 0)


def _held(inst: str, units: str, mv: str) -> sp.PositionRow:
    return dataclasses.replace(
        pos(inst, units, mv), cash_equivalent=False, counted_in_cash="no"
    )


@pytest.fixture
def live(world: World, monkeypatch) -> World:
    source = pm_canonical.CanonicalPositions(
        SqlTarget("live", world.reader_conn, "mysql"), world.owner, clock=lambda: NOW
    )
    monkeypatch.setattr(pm_canonical, "from_env", lambda env=None: source)
    monkeypatch.setattr(portfolio_canonical, "_today", lambda: "2026-12-02")
    return world


def test_lots_are_the_effective_generation_as_pdp_reader(live: World):
    w = live
    a, b, _c = w.inst
    w.publish(cand(w, [_held(a, "10", "100")], as_of=T0 - timedelta(days=2)))
    w.publish(cand(w, [_held(a, "10", "120"), _held(b, "1", "50")], as_of=T0))
    got = portfolio_canonical.read()
    assert sorted(got.lots["current_value"]) == [50.0, 120.0]
    assert len(got.lineage["generation_ids"]) == 1
    assert got.lineage["privacy_classification"] == "private_no_model"
    summary = portfolio_canonical.summary(got)
    assert sorted(summary["total_current_value"]) == [50.0, 120.0]


def test_history_reads_the_superseded_generation_as_pdp_reader(live: World):
    w = live
    a = w.inst[0]
    w.publish(cand(w, [_held(a, "10", "100")], as_of=T0 - timedelta(days=2)))
    w.publish(cand(w, [_held(a, "10", "120")], as_of=T0))
    points, lineage = portfolio_canonical.history()
    assert [p["total_current_value"] for p in points] == [100.0, 120.0]
    assert points[0]["generation_ids"] != points[1]["generation_ids"]
    assert len(lineage["generation_ids"]) == 2


def test_unknown_value_is_none_live(live: World):
    w = live
    unknown = dataclasses.replace(_held(w.inst[0], "1", "1"), market_value=NULL)
    w.publish(cand(w, [unknown], as_of=T0))
    got = portfolio_canonical.read()
    assert list(got.lots["current_value"].isna()) == [True]
    points, _ = portfolio_canonical.history()
    assert points[0]["total_current_value"] is None
