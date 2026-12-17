"""PM readers over the effective canonical generation (#1574, FS-033).

Synthetic fixtures only. The canonical store is a SQLite stand-in for the
``compat_portfolio_positions`` view (#1569); the legacy store is the usual
isolated sandbox. Nothing here touches MySQL or any broker.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.pm import canonical, drift, rebalance, rollup
from portfolio_utils.pm.widgets import render

from .test_rollup import AS_OF, HOUSEHOLD, add_positions, publish  # noqa: F401

OWNER = "owner-1"
NOW = datetime(2026, 7, 1, 12, 0, 0)
VIEW_DDL = (
    "CREATE TABLE compat_portfolio_positions (owner_id TEXT, account_id TEXT, "
    "generation_id TEXT, generation_no INTEGER, source_kind TEXT, "
    "completeness TEXT, snapshot_date TEXT, observed_at TEXT, account_name TEXT, "
    "symbol TEXT, current_value TEXT, current_value_state TEXT, "
    "quantity TEXT, quantity_state TEXT)"
)
BROKERAGE = "Brokerage (****0001)"
ROTH = "Roth IRA (****0003)"


def _row(
    account=BROKERAGE,
    symbol="VTI",
    value="600.00",
    *,
    gen="g1",
    no=1,
    completeness="complete",
    snapshot="2026-06-30 00:00:00",
    observed="2026-06-30 20:00:00",
    state="value",
    acct_id=None,
):
    return (
        OWNER,
        acct_id or account,
        gen,
        no,
        "snaptrade",
        completeness,
        snapshot,
        observed,
        account,
        symbol,
        value,
        state,
        "10",
        "value",
    )


def _store(tmp_path: Path, rows) -> SqlTarget:
    path = str(tmp_path / "canonical.sqlite")

    def connect():
        return sqlite3.connect(path)

    conn = sqlite3.connect(path)
    conn.execute(VIEW_DDL)
    conn.executemany(
        "INSERT INTO compat_portfolio_positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return SqlTarget("canonical-sandbox", connect, "sqlite")


def _source(tmp_path, rows, **kw) -> canonical.CanonicalPositions:
    return canonical.CanonicalPositions(
        _store(tmp_path, rows), OWNER, clock=lambda: NOW, **kw
    )


@pytest.fixture
def legacy(tmp_path):
    target = sandbox_target(str(tmp_path / "legacy.sqlite"))
    publish(target)
    return target


def test_reads_the_effective_generation_with_full_provenance(tmp_path):
    src = _source(
        tmp_path,
        [_row(), _row(symbol="BND", value="340.00"), _row(ROTH, "SCHD", "60.00")],
    )
    got = src.read("2026-07-01")
    assert {(p.account, p.symbol, p.value) for p in got.positions} == {
        (BROKERAGE, "VTI", 600.0),
        (BROKERAGE, "BND", 340.0),
        (ROTH, "SCHD", 60.0),
    }
    prov = got.provenance.as_dict()
    assert prov["source"] == "snaptrade"
    assert prov["cache_state"] == "hit"
    assert prov["as_of"] == "2026-06-30"
    assert prov["privacy_classification"] == ai_privacy.PRIVATE_NO_MODEL
    assert prov["coverage"] == [
        {"account": BROKERAGE, "generation_no": 1, "completeness": "complete"},
        {"account": ROTH, "generation_no": 1, "completeness": "complete"},
    ]
    assert not got.provenance.blocking


def test_two_generations_of_one_account_are_refused_never_summed(tmp_path):
    src = _source(tmp_path, [_row(gen="g1", no=1), _row(gen="g2", no=2)])
    got = src.read("2026-07-01")
    assert got.positions == []
    assert got.provenance.cache_state == "conflict"
    assert got.provenance.blocking


def test_generations_of_different_accounts_are_each_effective(tmp_path):
    src = _source(tmp_path, [_row(gen="g1", no=3), _row(ROTH, gen="g9", no=1)])
    got = src.read("2026-07-01")
    assert len(got.positions) == 2
    assert got.provenance.cache_state == "hit"


def test_no_rows_is_a_loud_miss_not_an_empty_household(tmp_path):
    got = _source(tmp_path, []).read("2026-07-01")
    assert got.positions == []
    assert got.provenance.cache_state == "miss"
    assert got.provenance.blocking


@pytest.mark.parametrize("completeness", ["partial", "legacy_unverified"])
def test_partial_coverage_is_loud(tmp_path, completeness):
    got = _source(tmp_path, [_row(completeness=completeness)]).read("2026-07-01")
    assert got.provenance.cache_state == "partial"
    assert got.provenance.blocking


def test_generation_after_as_of_is_not_used(tmp_path):
    got = _source(tmp_path, [_row(snapshot="2026-08-01 00:00:00")]).read("2026-07-01")
    assert got.positions == []
    assert got.provenance.cache_state == "miss"


def test_unknown_value_state_is_unknown_not_zero(tmp_path):
    got = _source(tmp_path, [_row(value=None, state="unavailable")]).read("2026-07-01")
    assert got.positions[0].value is None


def test_stale_generation_is_served_and_labelled(tmp_path):
    got = _source(tmp_path, [_row(observed="2026-06-20 00:00:00")]).read("2026-07-01")
    assert got.provenance.cache_state == "stale"
    assert got.positions and not got.provenance.blocking


def test_store_failure_is_unavailable(tmp_path):
    def boom():
        raise sqlite3.OperationalError("no")

    src = canonical.CanonicalPositions(
        SqlTarget("x", boom, "sqlite"), OWNER, clock=lambda: NOW
    )
    got = src.read("2026-07-01")
    assert got.provenance.cache_state == "unavailable"
    assert got.provenance.blocking


# -- rollup / drift / rebalance / widgets ------------------------------------------
def test_rollup_load_uses_canonical_and_carries_provenance(tmp_path, legacy):
    src = _source(tmp_path, [_row(), _row(symbol="BND", value="340.00")])
    inputs = rollup.load(legacy, as_of=AS_OF, canonical=src)
    result = rollup.build(inputs, "goal")
    assert result.total_value == 940.0
    doc = result.as_dict()
    assert doc["provenance"]["cache_state"] == "hit"
    assert doc["provenance"]["source"] == "snaptrade"
    assert result.meta()["cache_state"] == "hit"


def test_csv_only_behaviour_is_unchanged(tmp_path, legacy):
    add_positions(legacy)
    doc = rollup.compute(legacy, as_of=AS_OF).as_dict()
    assert "provenance" not in doc
    assert "cache_state" not in rollup.compute(legacy, as_of=AS_OF).meta()
    assert doc["total_value"] == 3550.0


def test_canonical_does_not_blend_with_legacy_csv_rows(tmp_path, legacy):
    add_positions(legacy)  # 3550 of legacy rows
    src = _source(tmp_path, [_row()])
    result = rollup.compute(legacy, as_of=AS_OF, canonical=src)
    assert result.total_value == 600.0


def test_missing_coverage_makes_rollup_status_unknown(tmp_path, legacy):
    result = rollup.compute(legacy, as_of=AS_OF, canonical=_source(tmp_path, []))
    assert result.status in ("unknown", "unavailable")
    assert result.as_dict()["provenance"]["cache_state"] == "miss"


def test_lineage_is_private_and_view_is_stamped(tmp_path, legacy):
    src = _source(tmp_path, [_row()])
    with rollup.use_canonical(src):
        out = render(legacy, "rollup", {"as_of": AS_OF, "household_id": HOUSEHOLD})
    assert out[ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL
    assert out["provenance"]["privacy_classification"] == ai_privacy.PRIVATE_NO_MODEL


def test_drift_rows_with_partial_coverage_are_not_confident(tmp_path, legacy):
    src = _source(tmp_path, [_row(completeness="partial")])
    with rollup.use_canonical(src):
        inputs, result = drift.compute(
            legacy, {"as_of": AS_OF, "household_id": HOUSEHOLD}
        )
    rows = drift.drift_rows(
        result,
        {
            "target_band": [
                {"dimension": "goal", "bucket": "Retirement", "target_pct": 50}
            ]
        },
    )
    assert rows
    for row in rows:
        assert row["band_status"] == "unknown"
        assert row["drift_pp"] is None
        assert row["cache_state"] == "partial"


def test_rebalance_refuses_to_propose_without_coverage(tmp_path, legacy):
    src = _source(tmp_path, [])
    with rollup.use_canonical(src):
        doc = rebalance.proposal(legacy, {"as_of": AS_OF, "household_id": HOUSEHOLD})
    assert doc["status"] in ("unknown", "unavailable")
    assert "coverage" in doc["rows"][0]["reason"]
    assert doc["cache_state"] == "miss"


def test_performance_history_stays_legacy_csv(tmp_path, legacy):
    from portfolio_utils.pm import performance  # noqa: PLC0415

    add_positions(legacy)
    with rollup.use_canonical(_source(tmp_path, [_row()])):
        run = performance._run(legacy, {"as_of": AS_OF})
    assert run.base.provenance is None
