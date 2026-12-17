"""Opt-in live test: PM canonical reader SQL on the real #1569 DDL (#1574).

Same gating and throwaway-server rules as ``test_snapshot_publisher_live.py``
(``PDP_DDL_SMOKE_DSN``, loopback only, never port 3306). The reader connects as
a user holding only ``pdp_reader``. All data is synthetic.
"""

# pylint: disable=redefined-outer-name,unused-import,too-many-locals
# ruff: noqa: S101,S608,D101,D102,D103,F401,F811

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

import pytest
from portfolio_utils.import_wizard.publish import SqlTarget
from portfolio_utils.pm import canonical
from portfolio_utils.portfolio_db.publish import snapshots as sp

from .test_ddl_live_smoke import (
    _account,
    _exec,
    _household,
    _offline,
    applied,
    schemas,
    smoke,
)
from .test_snapshot_publisher_live import (
    NULL,
    T0,
    World,
    cand,
    pos,
    val,
    world,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 2, 12, 0, 0)


def _source(w: World) -> canonical.CanonicalPositions:
    target = SqlTarget("live", w.reader_conn, "mysql")
    return canonical.CanonicalPositions(target, w.owner, clock=lambda: NOW)


def _second_account(w: World) -> str:
    hh = _household(w.admin(), w.s.core_db, w.owner, "h2")
    account = _account(w.admin(), w.s.core_db, w.owner, hh, "Roth ...0003")
    w.link(account)
    return account


def _cash(w: World, account: str, amount: str, **kw) -> sp.SnapshotCandidate:
    return cand(
        w,
        [],
        account_id=account,
        resource="balances",
        completeness="complete",
        positions=(),
        balances=(sp.BalanceRow("cash", "USD", val(amount)),),
        **kw,
    )


def test_generation_list_cash_and_partial_zero_row_account(world: World, monkeypatch):
    w = world
    a, b, _c = w.inst
    roth = _second_account(w)
    held = {"cash_equivalent": False, "counted_in_cash": "no"}  # #1572: explicit
    rows = [dataclasses.replace(pos(a, "10", "100"), **held)]
    rows.append(dataclasses.replace(pos(b, "1", "50"), **held))
    w.publish(cand(w, rows))
    w.publish(_cash(w, w.account, "25.5"))
    # A zero-row partial generation is invisible to the positions view. The
    # publisher refuses partial (FR-032; only the legacy importer writes it), so
    # let this one candidate through as a stand-in for that header.
    monkeypatch.setattr(sp, "COMPLETE_EMPTY", "partial")
    w.publish(cand(w, [], account_id=roth, completeness="partial"))
    got = _source(w).read("2026-12-02")
    prov = got.provenance
    assert prov.cache_state == "partial" and prov.blocking
    assert {c["completeness"] for c in prov.coverage} == {"complete", "partial"}
    assert len(prov.coverage) == 2  # the zero-row account is still an account
    values = {(p.symbol): p.value for p in got.positions}
    assert values == {"AAA": 100.0, "BBB": 50.0, "CASH": 25.5}
    cash = [c for c in prov.coverage if "balances_generation_no" in c]
    assert cash and cash[0]["cash"] == "present"
    roth_cov = [c for c in prov.coverage if c.get("completeness") == "partial"]
    assert roth_cov[0]["cash"] == "missing"  # AT-11: cash absent, never zero


def test_complete_empty_everywhere_is_a_hit_not_a_miss(world: World):
    w = world
    w.publish(cand(w, []))  # complete_empty positions
    w.publish(cand(w, [], resource="balances", positions=(), balances=()))
    got = _source(w).read("2026-12-02")
    assert got.positions == []
    assert got.provenance.cache_state == "hit"
    assert got.provenance.coverage[0]["completeness"] == "complete_empty"


def test_superseded_generation_is_not_read(world: World):
    w = world
    a, b, c = w.inst
    w.publish(cand(w, [pos(a, "1", "999")]))
    w.publish(cand(w, [pos(c, "5", "50")], as_of=T0 + timedelta(days=1)))
    w.publish(_cash(w, w.account, "1"))
    got = _source(w).read("2026-12-02")
    assert {p.symbol: p.value for p in got.positions} == {"CCC": 50.0, "CASH": 1.0}
    assert got.provenance.coverage[0]["generation_no"] == 2


def test_no_generation_is_a_miss(world: World):
    assert _source(world).read("2026-12-02").provenance.cache_state == "miss"


def _legacy_world(w: World, monkeypatch):
    """Stand-in for a legacy-import account: csv_legacy, ``legacy_unverified``.

    The publisher refuses both (only the legacy importer writes them, and it
    publishes no generation), so let this one candidate through, as above.
    """
    monkeypatch.setattr(
        sp, "PUBLISHABLE_SOURCES", (*sp.PUBLISHABLE_SOURCES, "csv_legacy")
    )
    monkeypatch.setattr(sp, "COMPLETE", "legacy_unverified")
    a, b, _c = w.inst
    unknown = {"cash_equivalent": None, "counted_in_cash": "unresolved"}
    rows = [
        dataclasses.replace(pos(a, "10", "100"), **unknown),
        dataclasses.replace(pos(b, "1", "50"), **unknown),
    ]
    w.publish(
        cand(
            w,
            rows,
            source_kind="csv_legacy",
            completeness="legacy_unverified",
            adapter_version="legacy_import/1",
        )
    )


def test_legacy_account_cash_is_a_labelled_source_not_missing(
    world: World, monkeypatch
):
    """#1613: no balances generation; the CSV sweep rows are counted once."""
    _legacy_world(world, monkeypatch)
    got = _source(world).read("2026-12-02")
    cov = got.provenance.coverage[0]
    assert cov["cash"] == "legacy_positions"
    assert cov["completeness"] == "legacy_unverified"
    assert {p.symbol: p.value for p in got.positions} == {"AAA": 100.0, "BBB": 50.0}
    assert got.provenance.source == "csv_legacy" and got.provenance.blocking


def test_legacy_rows_with_unknown_flag_and_a_balance_are_unresolved(
    world: World, monkeypatch
):
    _legacy_world(world, monkeypatch)
    monkeypatch.setattr(sp, "COMPLETE", "complete")  # a verified balance
    world.publish(_cash(world, world.account, "25.5"))
    got = _source(world).read("2026-12-02")
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert got.provenance.blocking
