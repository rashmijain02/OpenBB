"""PM readers over the effective canonical generation (#1574, FS-033).

Synthetic fixtures only. The canonical store is a SQLite stand-in for the
``compat_portfolio_positions`` view (#1569); the legacy store is the usual
isolated sandbox. Nothing here touches MySQL or any broker.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.pm import canonical, drift, rebalance, rollup
from portfolio_utils.pm.asset_class import CLASSES
from portfolio_utils.pm.widgets import render
from portfolio_utils.portfolio_db.read_api.service import ReadService

from ..portfolio_db import read_api_fakes as fakes
from .test_drift import StubFunds
from .test_rollup import AS_OF, HOUSEHOLD, add_positions, publish  # noqa: F401

OWNER = "owner-1"
NOW = datetime(2026, 7, 1, 12, 0, 0)
DDL = (
    "CREATE TABLE canonical_generations (id TEXT, owner_id TEXT, account_id TEXT, "
    "resource TEXT, generation_no INTEGER, snapshot_id TEXT, effective_marker INT)",
    "CREATE TABLE account_snapshots (id TEXT, owner_id TEXT, source_kind TEXT, "
    "completeness TEXT, row_count INT, valid_as_of TEXT, observed_at TEXT)",
    "CREATE TABLE accounts (id TEXT, owner_id TEXT, legacy_label TEXT, "
    "masked_label TEXT, lifecycle TEXT)",
    "CREATE TABLE position_snapshots (owner_id TEXT, snapshot_id TEXT, "
    "cash_equivalent INT, counted_in_cash TEXT)",
    "CREATE TABLE balances (owner_id TEXT, snapshot_id TEXT, component TEXT, "
    "currency TEXT, amount TEXT, amount_state TEXT, sign_convention TEXT)",
    "CREATE TABLE compat_portfolio_positions (owner_id TEXT, generation_id TEXT, "
    "symbol TEXT, current_value TEXT, current_value_state TEXT, currency TEXT, "
    "counted_in_cash TEXT)",
)
BROKERAGE = "Brokerage (****0001)"
ROTH = "Roth IRA (****0003)"


def pos(
    symbol="VTI",
    value="600.00",
    *,
    state="value",
    ccy="USD",
    counted="no",
    cash_eq: int | None = 0,
):
    return {
        "symbol": symbol,
        "value": value,
        "state": state,
        "ccy": ccy,
        "counted": counted,
        "cash_eq": cash_eq,
    }


def gen(
    account=BROKERAGE,
    resource="positions",
    rows=None,
    *,
    gid=None,
    no=1,
    completeness="complete",
    day="2026-06-30",
    observed="2026-06-30 20:00:00",
    effective=1,
    count=None,
    cash=None,
    source="snaptrade",
):
    """One generation: ``rows`` (positions) or ``cash`` [(ccy, amount, state, sign)]."""
    rows = [pos()] if rows is None and resource == "positions" else (rows or [])
    return {
        "account": account,
        "resource": resource,
        "rows": rows,
        "gid": gid,
        "no": no,
        "completeness": completeness,
        "day": day,
        "observed": observed,
        "effective": effective,
        "count": count,
        "cash": cash or [],
        "source": source,
    }


def _store(tmp_path: Path, gens) -> SqlTarget:
    path = str(tmp_path / "canonical.sqlite")
    conn = sqlite3.connect(path)
    for ddl in DDL:
        conn.execute(ddl)
    for n, g in enumerate(gens):
        gid, snap = g["gid"] or f"g{n}", f"s{n}"
        rows = g["rows"] if g["resource"] == "positions" else g["cash"]
        count = len(rows) if g["count"] is None else g["count"]
        conn.execute(
            "INSERT INTO canonical_generations VALUES (?,?,?,?,?,?,?)",
            (gid, OWNER, g["account"], g["resource"], g["no"], snap, g["effective"]),
        )
        conn.execute(
            "INSERT INTO account_snapshots VALUES (?,?,?,?,?,?,?)",
            (
                snap,
                OWNER,
                g["source"],
                g["completeness"],
                count,
                g["day"],
                g["observed"],
            ),
        )
        if not conn.execute(
            "SELECT 1 FROM accounts WHERE id = ?", (g["account"],)
        ).fetchone():
            conn.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?)",
                (g["account"], OWNER, g["account"], "x", "active"),
            )
        for r in g["rows"] if g["resource"] == "positions" else []:
            conn.execute(
                "INSERT INTO position_snapshots VALUES (?,?,?,?)",
                (OWNER, snap, r["cash_eq"], r["counted"]),
            )
            if g["effective"]:
                conn.execute(
                    "INSERT INTO compat_portfolio_positions VALUES (?,?,?,?,?,?,?)",
                    (
                        OWNER,
                        gid,
                        r["symbol"],
                        r["value"],
                        r["state"],
                        r["ccy"],
                        r["counted"],
                    ),
                )
        for ccy, amount, state, sign in g["cash"]:
            conn.execute(
                "INSERT INTO balances VALUES (?,?,?,?,?,?,?)",
                (OWNER, snap, "cash", ccy, amount, state, sign),
            )
    conn.commit()
    conn.close()
    return SqlTarget("canonical-sandbox", lambda: sqlite3.connect(path), "sqlite")


def _source(tmp_path, gens, **kw) -> canonical.CanonicalPositions:
    return canonical.CanonicalPositions(
        _store(tmp_path, gens), OWNER, clock=lambda: NOW, **kw
    )


def cash(amount="50.00", ccy="USD", state="value", sign="asset_positive"):
    return [(ccy, amount, state, sign)]


def bal(account=BROKERAGE, rows=None, **kw):
    return gen(account, "balances", cash=cash() if rows is None else rows, **kw)


@pytest.fixture
def legacy(tmp_path):
    target = sandbox_target(str(tmp_path / "legacy.sqlite"))
    publish(target)
    return target


def vals(got):
    return {(p.account, p.symbol): p.value for p in got.positions}


def test_reads_effective_generation_with_full_provenance(tmp_path):
    src = _source(
        tmp_path,
        [
            gen(rows=[pos(), pos("BND", "340.00")]),
            bal(),
            gen(ROTH, rows=[pos("SCHD", "60.00")], no=4),
            bal(ROTH, no=2),
        ],
    )
    got = src.read("2026-07-01")
    assert vals(got) == {
        (BROKERAGE, "VTI"): 600.0,
        (BROKERAGE, "BND"): 340.0,
        (BROKERAGE, "CASH"): 50.0,
        (ROTH, "SCHD"): 60.0,
        (ROTH, "CASH"): 50.0,
    }
    prov = got.provenance.as_dict()
    assert prov["source"] == "snaptrade"
    assert prov["cache_state"] == "hit"
    assert prov["as_of"] == "2026-06-30"
    assert prov["privacy_classification"] == ai_privacy.PRIVATE_NO_MODEL
    assert [c["account"] for c in prov["coverage"]] == [BROKERAGE, ROTH]
    assert prov["coverage"][1]["generation_no"] == 4
    assert prov["coverage"][1]["balances_generation_no"] == 2
    assert prov["coverage"][0]["cash"] == "present"
    assert not got.provenance.blocking


def test_two_effective_generations_of_one_account_are_refused(tmp_path):
    src = _source(tmp_path, [gen(gid="a", no=1), gen(gid="b", no=2), bal()])
    got = src.read("2026-07-01")
    assert got.positions == []
    assert got.provenance.cache_state == "conflict"
    assert got.provenance.blocking


def test_superseded_generation_is_never_read(tmp_path):
    old = gen(rows=[pos(value="9999.00")], no=1, effective=0)
    new = gen(rows=[pos(value="600.00")], no=2)
    got = _source(tmp_path, [old, new, bal()]).read("2026-07-01")
    assert vals(got)[(BROKERAGE, "VTI")] == 600.0


def test_row_count_disagreeing_with_header_is_a_conflict(tmp_path):
    got = _source(tmp_path, [gen(count=5), bal()]).read("2026-07-01")
    assert got.provenance.cache_state == "conflict"


def test_no_generation_at_all_is_a_loud_miss(tmp_path):
    got = _source(tmp_path, []).read("2026-07-01")
    assert got.positions == []
    assert got.provenance.cache_state == "miss"
    assert got.provenance.blocking


def test_complete_empty_is_a_real_zero_not_a_miss(tmp_path):
    src = _source(tmp_path, [gen(rows=[], completeness="complete_empty"), bal(rows=[])])
    got = src.read("2026-07-01")
    assert got.positions == []
    assert got.provenance.cache_state == "hit"
    assert got.provenance.coverage[0]["completeness"] == "complete_empty"
    assert not got.provenance.blocking


@pytest.mark.parametrize("completeness", ["partial", "legacy_unverified"])
def test_zero_row_partial_generation_still_counts_as_an_account(tmp_path, completeness):
    src = _source(
        tmp_path,
        [
            gen(rows=[pos()]),
            bal(),
            gen(ROTH, rows=[], completeness=completeness),
            bal(ROTH),
        ],
    )
    got = src.read("2026-07-01")
    assert got.provenance.cache_state == "partial"
    assert got.provenance.blocking
    roth = [c for c in got.provenance.coverage if c["account"] == ROTH][0]
    assert roth["completeness"] == completeness


@pytest.mark.parametrize("completeness", ["partial", "legacy_unverified"])
def test_partial_coverage_is_loud(tmp_path, completeness):
    got = _source(tmp_path, [gen(completeness=completeness), bal()]).read("2026-07-01")
    assert got.provenance.cache_state == "partial"
    assert got.provenance.blocking


def test_partial_balances_generation_is_partial(tmp_path):
    got = _source(tmp_path, [gen(), bal(completeness="partial")]).read("2026-07-01")
    assert got.provenance.cache_state == "partial"


def test_generation_after_as_of_is_not_used(tmp_path):
    got = _source(tmp_path, [gen(day="2026-08-01"), bal(day="2026-08-01")]).read(
        "2026-07-01"
    )
    assert got.positions == []
    assert got.provenance.cache_state == "miss"


def test_unknown_value_state_is_unknown_not_zero(tmp_path):
    got = _source(
        tmp_path, [gen(rows=[pos(value=None, state="unavailable")]), bal()]
    ).read("2026-07-01")
    assert vals(got)[(BROKERAGE, "VTI")] is None


def test_stale_generation_is_served_and_labelled(tmp_path):
    old = "2026-06-20 00:00:00"
    got = _source(tmp_path, [gen(observed=old), bal(observed=old)]).read("2026-07-01")
    assert got.provenance.cache_state == "stale"
    assert got.positions and not got.provenance.blocking


@pytest.mark.parametrize(
    ("observed", "state"),
    [("2026-06-30 00:00:01", "hit"), ("2026-06-30 00:00:00", "stale")],
)
def test_stale_boundary_is_the_shared_inclusive_36_hours(tmp_path, observed, state):
    # NOW is 2026-07-01 12:00: exactly 36 h old warns, as on every surface (#1691).
    got = _source(tmp_path, [gen(observed=observed), bal(observed=observed)]).read(
        "2026-07-01"
    )
    assert got.provenance.cache_state == state


def test_undated_generation_beside_a_fresh_one_is_unknown_not_fresh(tmp_path):
    # #1729: one fresh account plus one never-synced account is not "fresh".
    fresh = "2026-07-01 08:00:00"  # 4 h before NOW
    got = _source(
        tmp_path,
        [
            gen(observed=fresh),
            bal(observed=fresh),
            gen(ROTH, observed=None),
            bal(ROTH, observed=None),
        ],
    ).read("2026-07-01")
    assert got.provenance.freshness == "unknown"
    assert got.provenance.cache_state == "hit"  # unknown is not stale
    assert got.positions


def test_undated_generation_never_hides_a_stale_one(tmp_path):
    old = "2026-06-29 12:00:00"  # 48 h before NOW: warn
    gens = [gen(observed=old), bal(observed=old)]
    gens += [gen(ROTH, observed=None), bal(ROTH, observed=None)]
    got = _source(tmp_path, gens).read("2026-07-01")
    assert got.provenance.freshness == "warn"  # the worse class wins
    assert got.provenance.cache_state == "stale"


def test_store_failure_is_unavailable(tmp_path):
    def boom():
        raise sqlite3.OperationalError("no")

    src = canonical.CanonicalPositions(
        SqlTarget("x", boom, "sqlite"), OWNER, clock=lambda: NOW
    )
    got = src.read("2026-07-01")
    assert got.provenance.cache_state == "unavailable"
    assert got.provenance.blocking


# -- cash (AT-11) and currency --------------------------------------------------------
def test_brokerage_cash_is_folded_in_exactly_once(tmp_path):
    got = _source(tmp_path, [gen(), bal()]).read("2026-07-01")
    assert sum(1 for p in got.positions if p.symbol == "CASH") == 1
    assert vals(got)[(BROKERAGE, "CASH")] == 50.0


def test_missing_balances_generation_makes_cash_coverage_loud(tmp_path):
    got = _source(tmp_path, [gen()]).read("2026-07-01")
    assert got.provenance.cache_state == "partial"
    assert got.provenance.coverage[0]["cash"] == "missing"


def test_deposit_account_with_only_balances_is_present(tmp_path):
    got = _source(tmp_path, [bal("Checking (****0002)")]).read("2026-07-01")
    assert vals(got) == {("Checking (****0002)", "CASH"): 50.0}
    assert got.provenance.cache_state == "hit"


def test_counted_in_cash_sweep_is_not_double_counted(tmp_path):
    sweep = pos("SPAXX", "50.00", counted="yes", cash_eq=1)
    got = _source(tmp_path, [gen(rows=[pos(), sweep]), bal()]).read("2026-07-01")
    assert (BROKERAGE, "SPAXX") not in vals(got)
    assert vals(got)[(BROKERAGE, "CASH")] == 50.0
    assert sum(v for v in vals(got).values() if v) == 650.0


def test_unresolved_cash_equivalent_is_flagged_for_the_sweep_resolver(tmp_path):
    sweep = pos("SPAXX", "50.00", counted="unresolved", cash_eq=1)
    got = _source(tmp_path, [gen(rows=[pos(), sweep]), bal()]).read("2026-07-01")
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert got.provenance.cache_state == "partial"


def _legacy(rows, **kw):
    """Build a legacy-import positions generation (unverified, flags unresolved)."""
    return gen(rows=rows, source="csv_legacy", completeness="legacy_unverified", **kw)


def test_legacy_only_account_labels_its_cash_source_not_missing(tmp_path):
    """#1613: legacy cash lives in the CSV rows; it is labelled, never 'missing'."""
    sweep = pos("SPAXX", "50.00", counted="unresolved", cash_eq=None)
    held = pos("VTI", "600.00", counted="unresolved", cash_eq=None)
    got = _source(tmp_path, [_legacy([held, sweep])]).read("2026-07-01")
    cov = got.provenance.coverage[0]
    assert cov["cash"] == "legacy_positions"
    assert cov["completeness"] == "legacy_unverified"
    assert got.provenance.source == "csv_legacy"
    # the sweep is one holding row, counted once; no separate CASH row exists
    assert vals(got) == {(BROKERAGE, "SPAXX"): 50.0, (BROKERAGE, "VTI"): 600.0}
    # legacy stays unverified (owner G2 review): the read is still loud
    assert got.provenance.cache_state == "partial" and got.provenance.blocking


def test_non_legacy_account_without_balances_is_still_missing(tmp_path):
    got = _source(tmp_path, [gen(source="csv_import")]).read("2026-07-01")
    assert got.provenance.coverage[0]["cash"] == "missing"


def test_legacy_sweep_with_unknown_flag_and_a_balance_is_unresolved(tmp_path):
    """#1572 rule: an unknown cash_equivalent flag blocks; never double counted."""
    sweep = pos("SPAXX", "50.00", counted="unresolved", cash_eq=None)
    got = _source(tmp_path, [_legacy([sweep]), bal()]).read("2026-07-01")
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert got.provenance.blocking


def test_legacy_account_is_partial_even_if_labelled_complete(tmp_path, legacy):
    """#1613: the labelled legacy cash never reads as verified, whatever the header."""
    sweep = pos("SPAXX", "50.00", counted="unresolved", cash_eq=None)
    gens = [gen(rows=[pos(), sweep], source="csv_legacy", completeness="complete")]
    src = _source(tmp_path, gens)
    got = src.read("2026-07-01")
    assert got.provenance.coverage[0]["cash"] == "legacy_positions"
    assert got.provenance.cache_state == "partial" and got.provenance.blocking
    params = {"as_of": AS_OF, "household_id": HOUSEHOLD}
    with rollup.use_canonical(src):
        _inputs, result = drift.compute(legacy, params)
        proposal = rebalance.proposal(legacy, params)
    assert result.provenance.blocking
    assert proposal["status"] == "unknown"
    assert proposal["cache_state"] == "partial"
    assert [r["reason"] for r in proposal["rows"]][0]


@pytest.mark.parametrize("source", ["snaptrade", "csv_import", "manual"])
def test_unknown_cash_flag_with_a_balance_is_unresolved_for_any_source(
    tmp_path, source
):
    """#1572: cash_equivalent NULL + unresolved blocks, whatever the source."""
    row = pos("SPAXX", "50.00", counted="unresolved", cash_eq=None)
    got = _source(tmp_path, [gen(rows=[row], source=source), bal()]).read("2026-07-01")
    assert got.provenance.coverage[0]["cash"] == "unresolved"
    assert got.provenance.blocking


def test_explicitly_not_cash_unresolved_row_does_not_block_a_balance(tmp_path):
    held = pos("VTI", "600.00", counted="unresolved", cash_eq=0)
    got = _source(tmp_path, [gen(rows=[held]), bal()]).read("2026-07-01")
    assert got.provenance.coverage[0]["cash"] == "present"
    assert got.provenance.cache_state == "hit"


def test_non_asset_sign_or_unknown_cash_is_unknown(tmp_path):
    got = _source(tmp_path, [gen(), bal(rows=cash(sign="liability_positive"))]).read(
        "2026-07-01"
    )
    assert vals(got)[(BROKERAGE, "CASH")] is None


def test_mixed_currencies_are_never_summed(tmp_path):
    src = _source(
        tmp_path,
        [gen(), bal(rows=cash("70.00", "CAD"))],
    )
    got = src.read("2026-07-01")
    assert got.provenance.cache_state == "mixed_currency"
    assert got.provenance.blocking
    assert all(p.value is None for p in got.positions)


def test_single_non_usd_currency_is_summed(tmp_path):
    got = _source(
        tmp_path, [gen(rows=[pos(ccy="CAD")]), bal(rows=cash("5.00", "CAD"))]
    ).read("2026-07-01")
    assert got.provenance.cache_state == "hit"


# -- rollup / drift / rebalance / widgets ------------------------------------------
def household(*extra):
    return [gen(rows=[pos(), pos("BND", "340.00")]), bal(), *extra]


def test_rollup_load_uses_canonical_and_carries_provenance(tmp_path, legacy):
    inputs = rollup.load(legacy, as_of=AS_OF, canonical=_source(tmp_path, household()))
    result = rollup.build(inputs, "goal")
    assert result.total_value == 990.0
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
    src = _source(tmp_path, [gen(), bal()])
    result = rollup.compute(legacy, as_of=AS_OF, canonical=src)
    assert result.total_value == 650.0


def test_missing_coverage_makes_rollup_status_unknown(tmp_path, legacy):
    result = rollup.compute(legacy, as_of=AS_OF, canonical=_source(tmp_path, []))
    assert result.status == "unknown"
    assert result.as_dict()["provenance"]["cache_state"] == "miss"


def test_partial_coverage_alone_makes_rollup_status_unknown(tmp_path, legacy):
    """Every value is known; only the blocking coverage can lower the status."""
    src = _source(tmp_path, [gen(completeness="partial"), bal()])
    result = rollup.compute(legacy, as_of=AS_OF, canonical=src)
    assert all(h.value is not None for h in result.holdings)
    assert result.status == "unknown"


def test_lineage_is_private_and_view_is_stamped(tmp_path, legacy):
    with rollup.use_canonical(_source(tmp_path, household())):
        out = render(legacy, "rollup", {"as_of": AS_OF, "household_id": HOUSEHOLD})
    assert out[ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL
    assert out["provenance"]["privacy_classification"] == ai_privacy.PRIVATE_NO_MODEL


BAND = {
    "target_band": [{"dimension": "goal", "bucket": "Retirement", "target_pct": 50}]
}


def test_drift_rows_with_partial_coverage_are_not_confident(tmp_path, legacy):
    src = _source(tmp_path, [gen(completeness="partial"), bal()])
    with rollup.use_canonical(src):
        _inputs, result = drift.compute(
            legacy, {"as_of": AS_OF, "household_id": HOUSEHOLD}
        )
    rows = [r for r in drift.drift_rows(result, BAND) if r["target"] is not None]
    assert rows
    for row in rows:
        assert row["band_status"] == "unknown"
        assert row["drift_pp"] is None
        assert row["cache_state"] == "partial"


def test_target_drift_view_with_partial_coverage_is_not_confident(tmp_path, legacy):
    src = _source(tmp_path, [gen(completeness="partial"), bal()])
    with rollup.use_canonical(src):
        inputs, result = drift.compute(
            legacy, {"as_of": AS_OF, "household_id": HOUSEHOLD}
        )
    inputs.config["asset_class_target"] = [
        {"asset_class": CLASSES[0], "target_pct": 1, "band_pp": 0.5}
    ]
    doc = drift._target_doc(result, inputs, drift._classifier(inputs, StubFunds()))
    assert doc["cache_state"] == "partial"
    assert all(r["band_status"] != "out of band" for r in doc["rows"])
    assert any(r["drift_pp"] is None for r in doc["rows"] if r["target"] is not None)


def test_rebalance_refuses_to_propose_without_coverage(tmp_path, legacy):
    with rollup.use_canonical(_source(tmp_path, [])):
        doc = rebalance.proposal(legacy, {"as_of": AS_OF, "household_id": HOUSEHOLD})
    assert doc["status"] == "unknown"
    assert "coverage" in doc["rows"][0]["reason"]
    assert doc["cache_state"] == "miss"


def test_rebalance_refuses_to_propose_on_partial_coverage(tmp_path, legacy):
    src = _source(tmp_path, [gen(completeness="partial"), bal()])
    with rollup.use_canonical(src):
        doc = rebalance.proposal(legacy, {"as_of": AS_OF, "household_id": HOUSEHOLD})
    assert [r["action"] for r in doc["rows"]] == ["cannot propose"]
    assert "coverage" in doc["rows"][0]["reason"]
    assert doc["cache_state"] == "partial"


def test_performance_history_stays_legacy_csv(tmp_path, legacy):
    from portfolio_utils.pm import performance  # noqa: PLC0415

    add_positions(legacy)
    with rollup.use_canonical(_source(tmp_path, [gen(), bal()])):
        run = performance._run(legacy, {"as_of": AS_OF})
    assert run.base.provenance is None


# -- AT-30: advisor / PM / reporting parity ----------------------------------------
def test_three_readers_agree_on_totals_and_coverage(tmp_path, legacy):
    """Same synthetic generation, three views: one total, one coverage."""
    src = _source(
        tmp_path, household(gen(ROTH, rows=[pos("SCHD", "60.00")]), bal(ROTH))
    )
    params = {"as_of": AS_OF, "household_id": HOUSEHOLD}
    with rollup.use_canonical(src):
        pm_doc = render(legacy, "rollup", params)  # PM bucket view
        _inputs, result = drift.compute(legacy, params)  # advisor allocation reader
        report = rollup.compute(legacy, as_of=AS_OF)  # reporting reader
    assert pm_doc["total_value"] == result.total_value == report.total_value == 1100.0
    cov = [pm_doc["provenance"]["coverage"], result.provenance.as_dict()["coverage"]]
    assert cov[0] == cov[1] == report.as_dict()["provenance"]["coverage"]
    assert (
        pm_doc["provenance"]["cache_state"]
        == result.provenance.cache_state
        == report.provenance.cache_state
    )


def _api_id(label: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, label))


def _api_service(gens) -> ReadService:
    """Build the #1560 read service over the same synthetic generations."""
    store = fakes.FakeStore()
    accounts: dict[str, dict] = {}
    for n, g in enumerate(gens, start=1):
        acct, kind = g["account"], g["resource"]
        accounts.setdefault(
            acct,
            fakes.account_row(_api_id(acct), masked_label=rollup.mask_label(acct)),
        )
        rows = g["rows"] if kind == "positions" else g["cash"]
        header = fakes.generation(
            n,
            generation_no=g["no"],
            completeness=g["completeness"],
            source_kind=g["source"],
            row_count=len(rows),
            valid_as_of=datetime.fromisoformat(g["day"]),
            retrieved_at=datetime.fromisoformat(g["observed"]),
        )
        store.generations[(OWNER, _api_id(acct), kind)] = header
        if kind == "positions":
            store.positions[(OWNER, header["snapshot_id"])] = [
                fakes.position(
                    i,
                    primary_symbol=r["symbol"],
                    market_value=Decimal(r["value"]),
                    market_value_state=r["state"],
                    currency=r["ccy"],
                    cash_equivalent=r["cash_eq"],
                    counted_in_cash=r["counted"],
                )
                for i, r in enumerate(rows, start=1)
            ]
        else:
            store.balances[(OWNER, header["snapshot_id"])] = [
                {
                    "component": "cash",
                    "currency": ccy,
                    "amount": Decimal(amount),
                    "amount_state": state,
                    "sign_convention": sign,
                }
                for ccy, amount, state, sign in rows
            ]
    store.accounts[OWNER] = list(accounts.values())
    return ReadService(fakes.FakeRepository(store), clock=lambda: NOW)


def _api_view(gens) -> tuple[Decimal, list[dict]]:
    """Total and per-account coverage as a client of ``/api/v1/portfolio`` sees it."""
    svc = _api_service(gens)
    total, coverage = Decimal(0), []
    for acct in sorted({g["account"] for g in gens}, key=rollup.mask_label):
        pos_env = svc.read_resource(OWNER, _api_id(acct), "positions", limit=500)
        bal_env = svc.read_resource(OWNER, _api_id(acct), "balances", limit=500)
        balances = bal_env["data"] or []
        swept = bool(balances)  # a counted_in_cash='yes' row is inside the balance
        for row in pos_env["data"] or []:
            if row["market_value_state"] == "value" and not (
                swept and row["counted_in_cash"] == "yes"
            ):
                total += Decimal(row["market_value"])
        for row in balances:
            if row["amount_state"] == "value" and row["sign_convention"] == (
                "asset_positive"
            ):
                total += Decimal(row["amount"])
        meta = pos_env["meta"] if pos_env["data"] is not None else bal_env["meta"]
        maybe_inside = any(  # #1572: unknown flag + unresolved may be in the balance
            r["counted_in_cash"] == "unresolved" and r["cash_equivalent"] is not False
            for r in pos_env["data"] or []
        )
        if balances and maybe_inside:
            cash = "unresolved"
        elif balances:
            cash = "present"
        elif meta["source"] == "csv_legacy":
            cash = "legacy_positions"
        else:
            cash = "missing"
        coverage.append(
            {
                "account": rollup.mask_label(acct),
                "completeness": meta["coverage"]["completeness"],
                "cash": cash,
            }
        )
    return total, coverage


def _reader_views(tmp_path, legacy_target, gens):
    params = {"as_of": AS_OF, "household_id": HOUSEHOLD}
    with rollup.use_canonical(_source(tmp_path, gens)):
        pm_doc = render(legacy_target, "rollup", params)
        _inputs, result = drift.compute(legacy_target, params)
        report = rollup.compute(legacy_target, as_of=AS_OF)
    return pm_doc, result, report


def _sweep_world():
    sweep = pos("SPAXX", "50.00", counted="yes", cash_eq=1)
    return [gen(rows=[pos(), sweep]), bal(), gen(ROTH, rows=[pos("SCHD", "60.00")])]


def _legacy_world():
    held = pos("VTI", "600.00", counted="unresolved", cash_eq=None)
    sweep = pos("SPAXX", "50.00", counted="unresolved", cash_eq=None)
    return [_legacy([held, sweep]), _legacy([pos("SCHD", "60.00")], account=ROTH)]


def _unresolved_world():
    sweep = pos("SPAXX", "50.00", counted="unresolved", cash_eq=None)
    return [gen(rows=[pos(), sweep]), bal()]


@pytest.mark.parametrize(
    ("world", "total", "cache_state"),
    [
        (
            lambda: household(gen(ROTH, rows=[pos("SCHD", "60.00")]), bal(ROTH)),
            "1100",
            "hit",
        ),
        (_sweep_world, "710", "partial"),  # Roth has no balances generation
        (_legacy_world, "710", "partial"),  # legacy stays unverified
        (_unresolved_world, "700", "partial"),  # sweep may be inside the balance
    ],
    ids=["complete", "core-sweep-once", "legacy-only", "unresolved"],
)
def test_readers_match_the_read_api_on_totals_and_coverage(
    tmp_path, legacy, world, total, cache_state
):
    """AT-30 (#1613): advisor, PM and reporting readers equal ``/api/v1/portfolio``."""
    gens = world()
    pm_doc, advisor, report = _reader_views(tmp_path, legacy, gens)
    api_total, api_coverage = _api_view(gens)
    assert api_total == Decimal(total)
    assert Decimal(str(pm_doc["total_value"])) == api_total
    assert Decimal(str(advisor.total_value)) == api_total
    assert Decimal(str(report.total_value)) == api_total
    for doc_cov in (
        pm_doc["provenance"]["coverage"],
        advisor.provenance.as_dict()["coverage"],
        report.as_dict()["provenance"]["coverage"],
    ):
        mine = [{k: c[k] for k in ("account", "completeness", "cash")} for c in doc_cov]
        assert mine == api_coverage
    assert (
        pm_doc["provenance"]["cache_state"]
        == advisor.provenance.cache_state
        == report.provenance.cache_state
        == cache_state
    )


# -- opt-in wiring -------------------------------------------------------------------
def test_from_env_is_off_by_default():
    assert canonical.from_env({}) is None
    assert canonical.from_env({"PDP_PORTFOLIO_DB_HOST": "h"}) is None


def test_from_env_enabled_without_settings_fails_loud_and_never_uses_db_env():
    env = {
        canonical.ENABLE_ENV: "1",
        "DB_HOST": "h",
        "DB_USER": "u",
        "DB_PASSWORD": "p",
        "DB_NAME": "n",
    }
    with pytest.raises(canonical.CanonicalConfigError):
        canonical.from_env(env)
    env["PDP_READ_API_OWNER_ID"] = "0" * 8 + "-0000-0000-0000-" + "0" * 12
    with pytest.raises(canonical.CanonicalConfigError):  # no DB_* fallback
        canonical.from_env(env)


def test_from_env_builds_a_source():
    env = {
        canonical.ENABLE_ENV: "true",
        "PDP_READ_API_OWNER_ID": "0" * 8 + "-0000-0000-0000-" + "0" * 12,
        "PDP_PORTFOLIO_DB_HOST": "127.0.0.1",
        "PDP_PORTFOLIO_DB_PORT": "1",
        "PDP_PORTFOLIO_DB_USER": "u",
        "PDP_PORTFOLIO_DB_PASSWORD": "p",
        "PDP_PORTFOLIO_DB_NAME": "openbb_portfolio",
    }
    assert isinstance(canonical.from_env(env), canonical.CanonicalPositions)


# -- app wiring (opt-in, off by default) ---------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch, legacy):
    from fastapi.testclient import TestClient  # noqa: PLC0415
    from portfolio_utils.import_wizard.app import create_app  # noqa: PLC0415
    from portfolio_utils.import_wizard.service import Wizard  # noqa: PLC0415
    from portfolio_utils.import_wizard.store import EvidenceStore  # noqa: PLC0415

    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", "synthetic-test-token")
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.delenv(canonical.ENABLE_ENV, raising=False)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    add_positions(legacy)
    return TestClient(create_app(Wizard(store, legacy)))


AUTH = {"Authorization": "Bearer synthetic-test-token"}
Q = {"as_of": AS_OF, "household_id": HOUSEHOLD}


def test_route_is_csv_when_the_setting_is_off(client):
    got = client.get("/pm/rollup", params=Q, headers=AUTH).json()
    assert got["total_value"] == 3550.0
    assert "provenance" not in got


def test_route_enabled_without_settings_is_503_not_csv(client, monkeypatch):
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    for name in ("PDP_READ_API_OWNER_ID", "PDP_PORTFOLIO_DB_HOST"):
        monkeypatch.delenv(name, raising=False)
    for path in ("/pm/rollup", "/advisor/target_drift", "/advisor/goals"):
        assert client.get(path, params=Q, headers=AUTH).status_code == 503


def test_route_enabled_serves_the_canonical_generation(client, tmp_path, monkeypatch):
    src = _source(tmp_path, [gen(), bal()])
    monkeypatch.setattr(canonical, "from_env", lambda *_a, **_k: src)
    got = client.get("/pm/rollup", params=Q, headers=AUTH).json()
    assert got["total_value"] == 650.0
    assert got["provenance"]["cache_state"] == "hit"
    assert got[ai_privacy.CLASSIFICATION_KEY] == ai_privacy.PRIVATE_NO_MODEL


# ---- #1640: owner-approved pointer rollback label -------------------------------


def test_rolled_back_generation_is_read_and_labelled(tmp_path):
    """A generation in force below a newer one is an owner rollback: labelled."""
    kept = gen(rows=[pos(value="600.00")], no=1, effective=1)
    rolled_away = gen(rows=[pos(value="9999.00")], no=2, effective=0)
    old_cash = bal(no=1, effective=1)
    new_cash = bal(rows=cash("7777.00"), no=2, effective=0)
    got = _source(tmp_path, [kept, rolled_away, old_cash, new_cash]).read("2026-07-01")
    assert vals(got)[(BROKERAGE, "VTI")] == 600.0
    assert vals(got)[(BROKERAGE, "CASH")] == 50.0
    (entry,) = got.provenance.as_dict()["coverage"]
    assert entry["rolled_back"] is True and entry["balances_rolled_back"] is True
    assert got.provenance.cache_state == "hit"


def test_head_generation_carries_no_rollback_label(tmp_path):
    old = gen(rows=[pos(value="9999.00")], no=1, effective=0)
    new = gen(rows=[pos(value="600.00")], no=2)
    got = _source(tmp_path, [old, new, bal()]).read("2026-07-01")
    (entry,) = got.provenance.as_dict()["coverage"]
    assert "rolled_back" not in entry and "balances_rolled_back" not in entry
