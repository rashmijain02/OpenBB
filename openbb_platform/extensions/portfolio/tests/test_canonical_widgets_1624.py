"""portfolio_* widgets over accepted canonical generations (#1624, FS-032).

Synthetic fixtures only: the canonical store is a SQLite stand-in for
``openbb_portfolio`` (the same tables and a ``compat_portfolio_positions``
view with the published column names). No MySQL, broker or network access;
HOME is a temp dir and every DB setting points at a dead port.
"""

# ruff: noqa: D101,D103,S608
# pylint: disable=redefined-outer-name,missing-function-docstring,protected-access

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_portfolio import access, canonical, portfolio_router

pm_canonical = pytest.importorskip("portfolio_utils.pm.canonical")
publish = pytest.importorskip("portfolio_utils.import_wizard.publish")

TOKEN = "synthetic-test-token-1624"  # noqa: S105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OWNER = "00000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 11, 29, 10, 0, 0)
TS = "2026-11-28 21:00:00"  # 16:00 New York, Nov 28
ROUTES = (
    "/portfolio/positions",
    "/portfolio/summary",
    "/portfolio/allocation",
    "/portfolio/cost_basis",
    "/portfolio/tax_summary",
    "/portfolio/performance",
    "/portfolio/snapshots",
)

DDL = (
    "CREATE TABLE canonical_generations (id TEXT, owner_id TEXT, account_id TEXT, "
    "resource TEXT, generation_no INTEGER, snapshot_id TEXT, effective_marker INT, "
    "superseded_at TEXT)",
    "CREATE TABLE account_snapshots (id TEXT, owner_id TEXT, source_kind TEXT, "
    "completeness TEXT, row_count INT, valid_as_of TEXT, observed_at TEXT, "
    "source_ref TEXT)",
    "CREATE TABLE accounts (id TEXT, owner_id TEXT, legacy_label TEXT, "
    "masked_label TEXT, lifecycle TEXT)",
    "CREATE TABLE instruments (id TEXT, owner_id TEXT, primary_symbol TEXT, "
    "description TEXT)",
    "CREATE TABLE position_snapshots (owner_id TEXT, snapshot_id TEXT, "
    "instrument_id TEXT, units TEXT, units_state TEXT, market_value TEXT, "
    "market_value_state TEXT, cost_basis_per_unit TEXT, "
    "cost_basis_per_unit_state TEXT, cost_basis_total TEXT, "
    "cost_basis_total_state TEXT, currency TEXT, cash_equivalent INT, "
    "counted_in_cash TEXT, acquired_date TEXT, term TEXT, share_source TEXT)",
    "CREATE TABLE balances (owner_id TEXT, snapshot_id TEXT, component TEXT, "
    "currency TEXT, amount TEXT, amount_state TEXT, sign_convention TEXT)",
    # #1643 in-force intervals (#1659 reads them for history)
    "CREATE TABLE canonical_generation_intervals (id INTEGER PRIMARY KEY "
    "AUTOINCREMENT, owner_id TEXT, account_id TEXT, resource TEXT, "
    "generation_id TEXT, generation_no INTEGER, in_force_from TEXT, "
    "in_force_to TEXT, opened_by TEXT)",
    # the published view's column names (migrate_compat._POSITIONS_SELECT)
    "CREATE VIEW compat_portfolio_positions AS SELECT g.owner_id AS owner_id, "
    "g.account_id AS account_id, g.id AS generation_id, "
    "g.generation_no AS generation_no, s.source_kind AS source_kind, "
    "s.completeness AS completeness, s.valid_as_of AS snapshot_date, "
    "COALESCE(a.legacy_label, a.masked_label) AS account_name, "
    "i.primary_symbol AS symbol, i.description AS description, "
    "p.acquired_date AS acquired, p.term AS term, p.units AS quantity, "
    "p.units_state AS quantity_state, p.market_value AS current_value, "
    "p.market_value_state AS current_value_state, "
    "p.cost_basis_per_unit AS avg_cost_basis, "
    "p.cost_basis_per_unit_state AS avg_cost_basis_state, "
    "p.cost_basis_total AS cost_basis_total, "
    "p.cost_basis_total_state AS cost_basis_total_state, "
    "p.currency AS currency, p.share_source AS share_source, "
    "p.counted_in_cash AS counted_in_cash "
    "FROM canonical_generations g "
    "JOIN account_snapshots s ON s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "JOIN position_snapshots p ON p.owner_id = g.owner_id "
    "AND p.snapshot_id = g.snapshot_id "
    "JOIN accounts a ON a.owner_id = g.owner_id AND a.id = g.account_id "
    "JOIN instruments i ON i.owner_id = p.owner_id AND i.id = p.instrument_id "
    "WHERE g.resource = 'positions' AND g.effective_marker = 1",
)


@dataclass
class Lot:
    symbol: str
    value: str | None
    cost: str | None = "100.00"
    term: str = "Long"
    currency: str = "USD"


@dataclass
class Gen:
    account: str
    label: str
    lots: list[Lot] = field(default_factory=list)
    valid: str = TS
    completeness: str = "complete"
    no: int = 1
    effective: bool = True
    cash: bool = True  # an effective balances generation beside the positions
    positions: bool = True  # False: a balances-only account (no positions gen)
    lifecycle: str = "active"


# (account, generation id or None when erased, number, from, to, opened_by)
Interval = tuple[str, "str | None", int, str, "str | None", str]


def build(tmp_path: Path, gens: list[Gen], intervals: tuple[Interval, ...] = ()):
    path = str(tmp_path / "canonical.sqlite")
    conn = sqlite3.connect(path)
    for ddl in DDL:
        conn.execute(ddl)
    for acct, gid, no, start, end, by in intervals:  # inserted in order (ids)
        conn.execute(
            "INSERT INTO canonical_generation_intervals (owner_id, account_id, "
            "resource, generation_id, generation_no, in_force_from, in_force_to, "
            "opened_by) VALUES (?,?,?,?,?,?,?,?)",
            (OWNER, acct, "positions", gid, no, start, end, by),
        )
    for n, g in enumerate(gens):
        gid, snap = f"g{n}", f"s{n}"
        conn.execute(
            "INSERT INTO canonical_generations VALUES (?,?,?,?,?,?,?,?)",
            (
                gid if g.positions else f"unused{n}",
                OWNER,
                g.account,
                "positions" if g.positions else "unused",
                g.no,
                snap,
                1 if g.effective else None,
                None if g.effective else "2026-11-30 00:00:00",
            ),
        )
        conn.execute(
            "INSERT INTO account_snapshots VALUES (?,?,?,?,?,?,?,?)",
            (
                snap,
                OWNER,
                "snaptrade",
                g.completeness,
                len(g.lots),
                g.valid,
                g.valid,
                "b",
            ),
        )
        if not conn.execute(
            "SELECT 1 FROM accounts WHERE id=?", (g.account,)
        ).fetchone():
            conn.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?)",
                (g.account, OWNER, g.label, "masked", g.lifecycle),
            )
        if g.cash and g.effective:
            bid, bsnap = f"b{n}", f"bs{n}"
            conn.execute(
                "INSERT INTO canonical_generations VALUES (?,?,?,?,?,?,?,?)",
                (bid, OWNER, g.account, "balances", g.no, bsnap, 1, None),
            )
            conn.execute(
                "INSERT INTO account_snapshots VALUES (?,?,?,?,?,?,?,?)",
                (bsnap, OWNER, "snaptrade", "complete", 1, g.valid, g.valid, "b"),
            )
            conn.execute(
                "INSERT INTO balances VALUES (?,?,?,?,?,?,?)",
                (OWNER, bsnap, "cash", "USD", "25.00", "value", "asset_positive"),
            )
        for lot in g.lots:
            iid = f"i-{lot.symbol}"
            if not conn.execute(
                "SELECT 1 FROM instruments WHERE id=?", (iid,)
            ).fetchone():
                conn.execute(
                    "INSERT INTO instruments VALUES (?,?,?,?)",
                    (iid, OWNER, lot.symbol, f"Synthetic {lot.symbol}"),
                )
            conn.execute(
                "INSERT INTO position_snapshots VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    OWNER,
                    snap,
                    iid,
                    "1",
                    "value",
                    lot.value,
                    "value" if lot.value is not None else "unknown",
                    lot.cost,
                    "value" if lot.cost is not None else "unknown",
                    lot.cost,
                    "value" if lot.cost is not None else "unknown",
                    lot.currency,
                    0,
                    "no",
                    "2020-01-02",
                    lot.term,
                    "",
                ),
            )
    conn.commit()
    conn.close()
    return publish.SqlTarget(
        "canonical-sandbox", lambda: sqlite3.connect(path), "sqlite"
    )


BROKER = "Brokerage ****0001"
IRA = "Roth IRA ****0002"


def base() -> list[Gen]:
    return [
        Gen("a1", BROKER, [Lot("AAA", "300.00"), Lot("BBB", "150.00")]),
        Gen("a2", IRA, [Lot("AAA", "100.00", term="Short")]),
    ]


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    """Temp HOME, dead DB settings, flag off unless a test sets it."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for prefix in ("DB", "MYSQL"):
        monkeypatch.setenv(f"{prefix}_HOST", "127.0.0.1")
        monkeypatch.setenv(f"{prefix}_PORT", "1")
        monkeypatch.setenv(f"{prefix}_USER", "nobody")
        monkeypatch.setenv(f"{prefix}_PASSWORD", "x")
    monkeypatch.delenv(canonical.ENABLE_ENV, raising=False)
    monkeypatch.delenv("PDP_READ_API_OWNER_ID", raising=False)
    monkeypatch.delenv("PDP_PORTFOLIO_DB_HOST", raising=False)
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    monkeypatch.delenv(access.TOKEN_FILE_ENV, raising=False)
    # the legacy tables are never read with the flag on
    for name in (
        "get_positions_df",
        "get_portfolio_basket_df",
        "get_all_basket_snapshots_df",
    ):
        monkeypatch.setattr(portfolio_router, name, _legacy_read)


def _legacy_read(*_a, **_k):
    raise AssertionError("legacy table read")


@pytest.fixture
def on(tmp_path, monkeypatch):
    """Flag on over a store built by the test (``on(gens)``)."""

    def make(
        gens: list[Gen],
        today: str = "2026-11-30",
        intervals: tuple[Interval, ...] = (),
    ):
        sub = tmp_path / f"db{len(list(tmp_path.iterdir()))}"
        sub.mkdir()
        source = pm_canonical.CanonicalPositions(
            build(sub, gens, intervals), OWNER, clock=lambda: NOW
        )
        monkeypatch.setenv(canonical.ENABLE_ENV, "1")
        monkeypatch.setattr(pm_canonical, "from_env", lambda env=None: source)
        monkeypatch.setattr(canonical, "_today", lambda: today)
        app = FastAPI()
        app.include_router(portfolio_router.router)
        return TestClient(app)

    return make


def by(rows, key):
    return {r[key]: r for r in rows}


# -- flag off: unchanged ---------------------------------------------------------------
class _LegacyHit(Exception):
    """Raised by a stub legacy reader: proves the legacy path answered."""


@pytest.mark.parametrize("path", ROUTES)
def test_flag_off_reads_the_legacy_tables_and_the_manifest_is_unchanged(
    monkeypatch, path
) -> None:
    def never(*_a, **_k):
        raise AssertionError("canonical read with the flag off")

    monkeypatch.setattr(canonical, "read", never)
    monkeypatch.setattr(canonical, "history", never)
    seen = []

    def legacy(name):
        def read(*_a, **_k):
            seen.append(name)
            raise _LegacyHit(name)

        return read

    for name in (
        "get_positions_df",
        "get_portfolio_basket_df",
        "get_all_basket_snapshots_df",
    ):
        monkeypatch.setattr(portfolio_router, name, legacy(name))
    app = FastAPI()
    app.include_router(portfolio_router.router)
    client = TestClient(app)
    with pytest.raises(_LegacyHit):
        client.get(path, headers=AUTH)
    assert len(seen) == 1
    manifest = client.get("/portfolio/widgets.json").json()
    assert not any(
        manifest[w].get("disableRetrievalForCopilot") for w in canonical.WIDGET_IDS
    )


# -- flag on --------------------------------------------------------------------------
def test_manifest_disables_ai_retrieval_for_every_portfolio_widget(on) -> None:
    manifest = on(base()).get("/portfolio/widgets.json").json()
    assert set(canonical.WIDGET_IDS) <= set(manifest)
    assert all(
        manifest[w]["disableRetrievalForCopilot"] is True for w in canonical.WIDGET_IDS
    )


@pytest.mark.parametrize("path", ROUTES)
def test_every_route_needs_the_owner_token(on, path) -> None:
    assert on(base()).get(path).status_code == 403


@pytest.mark.parametrize("path", ROUTES)
def test_unconfigured_is_503_names_only_never_the_legacy_tables(
    monkeypatch, path
) -> None:
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    app = FastAPI()
    app.include_router(portfolio_router.router)
    res = TestClient(app).get(path, headers=AUTH)
    assert res.status_code == 503
    assert "PDP_READ_API_OWNER_ID" in res.json()["detail"]


@pytest.mark.parametrize("path", ROUTES)
def test_every_row_carries_lineage_and_private_no_model(on, path) -> None:
    rows = on(base()).get(path, headers=AUTH).json()
    assert rows
    for row in rows:
        assert row[canonical.CLASSIFICATION_KEY] == "private_no_model"
        assert row["source"] == "snaptrade" and row["as_of"] == "2026-11-28"
        assert row["cache_state"] == "hit"
    prov = rows[0]["provenance"]
    assert {c["account"] for c in prov["coverage"]} == {BROKER, IRA}
    assert prov["generation_ids"] == ["g0", "g1"]
    assert prov[canonical.CLASSIFICATION_KEY] == "private_no_model"


def test_positions_are_the_effective_lots_with_exact_gain(on) -> None:
    rows = on(base()).get("/portfolio/positions", headers=AUTH).json()
    assert [(r["account_name"], r["symbol"], r["current_value"]) for r in rows] == [
        (BROKER, "AAA", 300.0),
        (BROKER, "BBB", 150.0),
        (IRA, "AAA", 100.0),
    ]
    assert by(rows, "current_value")[300.0]["total_gain_loss"] == 200.0
    assert by(rows, "current_value")[300.0]["pct_gain_loss"] == 200.0


def test_unknown_value_is_none_and_its_totals_are_none(on) -> None:
    gens = [Gen("a1", BROKER, [Lot("AAA", "300.00"), Lot("AAA", None)])]
    client = on(gens)
    lots = client.get("/portfolio/positions", headers=AUTH).json()
    assert sorted(r["current_value"] is None for r in lots) == [False, True]
    summary = client.get("/portfolio/summary", headers=AUTH).json()
    assert summary[0]["total_current_value"] is None  # never 300 + 0
    assert summary[0]["total_gain_loss"] is None
    assert summary[0]["portfolio_weight_pct"] is None
    alloc = client.get("/portfolio/allocation", headers=AUTH).json()
    assert alloc[0]["total_value"] is None


def test_summary_totals_and_weights(on) -> None:
    rows = on(base()).get("/portfolio/summary", headers=AUTH).json()
    got = by(rows, "symbol")
    assert got["AAA"]["total_current_value"] == 400.0
    assert got["AAA"]["portfolio_weight_pct"] == round(400 / 550 * 100, 2)
    assert got["BBB"]["pct_return"] == 50.0
    perf = on(base()).get("/portfolio/performance", headers=AUTH).json()
    assert [r["symbol"] for r in perf] == ["AAA", "BBB"]


def test_allocation_and_tax_summary_group_per_account(on) -> None:
    client = on(base())
    alloc = by(client.get("/portfolio/allocation", headers=AUTH).json(), "account_name")
    assert (alloc[BROKER]["num_symbols"], alloc[BROKER]["total_value"]) == (2, 450.0)
    tax = client.get("/portfolio/tax_summary", headers=AUTH).json()
    assert {(r["account_name"], r["term"], r["num_lots"]) for r in tax} == {
        (BROKER, "Long", 2),
        (IRA, "Short", 1),
    }


def test_two_currencies_are_never_summed_into_one_weight(on) -> None:
    gens = [
        Gen("a1", BROKER, [Lot("AAA", "300.00"), Lot("CCC", "50.00", currency="CAD")])
    ]
    rows = on(gens).get("/portfolio/summary", headers=AUTH).json()
    assert rows[0]["cache_state"] == "mixed_currency"
    assert all(r["portfolio_weight_pct"] is None for r in rows)
    # each total stays inside its own currency
    assert {r["symbol"]: r["currency"] for r in rows} == {"AAA": "USD", "CCC": "CAD"}


def test_partial_generation_makes_every_row_partial(on) -> None:
    gens = [
        base()[0],
        Gen("a2", IRA, [Lot("AAA", "100.00")], completeness="legacy_unverified"),
    ]
    for path in ROUTES[:6]:
        rows = on(gens).get(path, headers=AUTH).json()
        assert {r["cache_state"] for r in rows} == {"partial"}, path


def test_generation_after_the_as_of_is_not_shown(on) -> None:
    gens = [
        base()[0],
        Gen("a2", IRA, [Lot("ZZZ", "10.00")], valid="2026-11-29 21:00:00"),
    ]
    rows = (
        on(gens)
        .get(
            "/portfolio/positions", params={"snapshot_date": "2026-11-28"}, headers=AUTH
        )
        .json()
    )
    assert "ZZZ" not in {r["symbol"] for r in rows}
    assert {r["cache_state"] for r in rows} == {"partial"}  # excluded, never complete


def test_before_the_first_snapshot_is_one_status_row(on) -> None:
    rows = (
        on(base())
        .get("/portfolio/summary", params={"snapshot_date": "2026-11-01"}, headers=AUTH)
        .json()
    )
    assert len(rows) == 1 and rows[0]["cache_state"] == "no_historical_snapshot"
    assert "symbol" not in rows[0]


def test_owner_filter_is_refused_not_ignored(on) -> None:
    client = on(base())
    for path in (
        "/portfolio/positions",
        "/portfolio/allocation",
        "/portfolio/tax_summary",
    ):
        assert client.get(path, params={"owner": "X"}, headers=AUTH).status_code == 422


def test_bad_snapshot_date_is_422(on) -> None:
    res = on(base()).get(
        "/portfolio/positions", params={"snapshot_date": "x"}, headers=AUTH
    )
    assert res.status_code == 422


def test_unavailable_store_is_503(monkeypatch) -> None:
    def boom():
        raise OSError("down")

    source = pm_canonical.CanonicalPositions(
        publish.SqlTarget("x", boom, "sqlite"), OWNER
    )
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    monkeypatch.setattr(pm_canonical, "from_env", lambda env=None: source)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    for path in ROUTES:
        assert TestClient(app).get(path, headers=AUTH).status_code == 503, path


# -- history over superseded generations (item 3) -------------------------------------
def test_history_reads_superseded_generations_and_labels_each_point(on) -> None:
    gens = [
        Gen(
            "a1",
            BROKER,
            [Lot("AAA", "200.00")],
            valid="2026-11-20 21:00:00",
            effective=False,
        ),
        Gen("a1", BROKER, [Lot("AAA", "300.00")], valid=TS, no=2),
        Gen("a2", IRA, [Lot("BBB", "100.00")], valid="2026-11-25 21:00:00"),
    ]
    rows = on(gens).get("/portfolio/snapshots", headers=AUTH).json()
    points = by(rows, "snapshot_date")
    assert list(points) == ["2026-11-20", "2026-11-25", "2026-11-28"]
    assert points["2026-11-20"]["total_current_value"] == 200.0
    assert points["2026-11-20"]["generation_ids"] == "g0"
    assert points["2026-11-20"]["cache_state"] == "partial"  # a2 not yet published
    assert points["2026-11-25"]["total_current_value"] == 300.0
    assert points["2026-11-25"]["generation_ids"] == "g0, g2"
    assert points["2026-11-28"]["total_current_value"] == 400.0
    assert points["2026-11-28"]["generation_ids"] == "g1, g2"
    assert points["2026-11-28"]["cache_state"] == "hit"
    assert rows[0]["provenance"]["generation_ids"] == ["g0", "g1", "g2"]


def test_history_account_covered_without_a_positions_generation_is_partial(
    on,
) -> None:
    """An account the read covers (balances only) is missing from every point."""
    gens = [
        Gen("a1", BROKER, [Lot("AAA", "300.00")]),
        Gen("a2", IRA, [], positions=False),
    ]
    rows = on(gens).get("/portfolio/snapshots", headers=AUTH).json()
    assert len(rows) == 1
    assert rows[0]["total_current_value"] == 300.0
    assert rows[0]["accounts"] == 1
    assert rows[0]["cache_state"] == "partial"
    assert rows[0]["provenance"]["cache_state"] == "partial"


def test_history_covered_accounts_all_published_is_hit(on) -> None:
    """Each covered account has a positions generation: not partial."""
    rows = on(base()).get("/portfolio/snapshots", headers=AUTH).json()
    assert [r["cache_state"] for r in rows] == ["hit"]


def test_history_point_with_an_unknown_value_has_no_total(on) -> None:
    gens = [Gen("a1", BROKER, [Lot("AAA", None)])]
    rows = on(gens).get("/portfolio/snapshots", headers=AUTH).json()
    assert rows[0]["total_current_value"] is None and rows[0]["lots"] == 1


# -- #1659: history excludes generations the owner rolled away from -------------------
T1, T2, T3, T4, T5 = (f"2026-11-2{d} 22:00:00" for d in (0, 5, 6, 8, 9))
D20, D25, D28 = "2026-11-20 21:00:00", "2026-11-25 21:00:00", TS


def _chain(*effective: bool) -> list[Gen]:
    """a1 positions g0 (11-20), g1 (11-25)[, g2 (11-28)]; numbers 1, 2, 3."""
    days = (D20, D25, D28)
    return [
        Gen(
            "a1",
            BROKER,
            [Lot("AAA", f"{n + 1}00.00")],
            valid=days[n],
            no=n + 1,
            effective=eff,
        )
        for n, eff in enumerate(effective)
    ]


def test_history_excludes_a_generation_the_owner_rolled_away_from(on) -> None:
    # g0, g1, then the owner rolled g1 back to g0 (g0 in force again)
    ivs = (
        ("a1", "g0", 1, T1, T2, "publish"),
        ("a1", "g1", 2, T2, T3, "publish"),
        ("a1", "g0", 1, T3, None, "rollback"),
    )
    rows = (
        on(_chain(True, False), intervals=ivs)
        .get("/portfolio/snapshots", headers=AUTH)
        .json()
    )
    points = by(rows, "snapshot_date")
    assert list(points) == ["2026-11-20"]  # g1's day is gone with it
    assert points["2026-11-20"]["generation_ids"] == "g0"
    assert points["2026-11-20"]["total_current_value"] == 100.0
    prov = rows[0]["provenance"]
    assert prov["generation_ids"] == ["g0"]
    assert prov["rolled_back_excluded"] == 1  # a count, never an id
    assert "g1" not in json.dumps(rows)


def test_rolled_back_count_skips_an_excluded_lifecycle_account(on) -> None:
    # #1775: a2 (excluded lifecycle) also rolled g3 back to g2; history never
    # lists a2, so its rolled-away generation is not counted either
    ivs = (
        ("a1", "g0", 1, T1, T2, "publish"),
        ("a1", "g1", 2, T2, T3, "publish"),
        ("a1", "g0", 1, T3, None, "rollback"),
        ("a2", "g2", 1, T1, T2, "publish"),
        ("a2", "g3", 2, T2, T3, "publish"),
        ("a2", "g2", 1, T3, None, "rollback"),
    )
    gens = [
        *_chain(True, False),
        Gen("a2", IRA, [Lot("CCC", "50.00")], valid=D20, lifecycle="excluded"),
        Gen(
            "a2",
            IRA,
            [Lot("CCC", "60.00")],
            valid=D25,
            no=2,
            effective=False,
            lifecycle="excluded",
        ),
    ]
    rows = on(gens, intervals=ivs).get("/portfolio/snapshots", headers=AUTH).json()
    prov = rows[0]["provenance"]
    assert prov["generation_ids"] == ["g0"]
    assert prov["rolled_back_excluded"] == 1  # a1's g1 only


def test_history_keeps_a_generation_rolled_back_to_again(on) -> None:
    # g0, g1, rollback to g0, g2, rollback g2 -> g1: g1 is in force again;
    # g0 was left by a publish (kept), g2 was rolled away from (excluded)
    ivs = (
        ("a1", "g0", 1, T1, T2, "publish"),
        ("a1", "g1", 2, T2, T3, "publish"),
        ("a1", "g0", 1, T3, T4, "rollback"),
        ("a1", "g2", 3, T4, T5, "publish"),
        ("a1", "g1", 2, T5, None, "rollback"),
    )
    gens = _chain(False, True, False)
    rows = on(gens, intervals=ivs).get("/portfolio/snapshots", headers=AUTH).json()
    points = by(rows, "snapshot_date")
    assert list(points) == ["2026-11-20", "2026-11-25"]
    assert points["2026-11-25"]["generation_ids"] == "g1"
    assert rows[0]["provenance"]["generation_ids"] == ["g0", "g1"]


def test_history_excludes_a_backfilled_move_back(on) -> None:
    # the backfill labels every row ``backfill``: a move to a lower number is
    # still an owner rollback (publishers never move back)
    ivs = (
        ("a1", "g0", 1, T1, T2, "backfill"),
        ("a1", "g1", 2, T2, T3, "backfill"),
        ("a1", "g0", 1, T3, None, "backfill"),
    )
    rows = (
        on(_chain(True, False), intervals=ivs)
        .get("/portfolio/snapshots", headers=AUTH)
        .json()
    )
    assert [r["snapshot_date"] for r in rows] == ["2026-11-20"]


def test_history_without_intervals_keeps_the_business_date_rule(on) -> None:
    # a chain with no interval yet (backfill not applied): nothing is excluded
    rows = on(_chain(True, False)).get("/portfolio/snapshots", headers=AUTH).json()
    assert [r["snapshot_date"] for r in rows] == ["2026-11-20", "2026-11-25"]
    assert rows[0]["provenance"]["rolled_back_excluded"] == 0


def test_canary_erased_generation_never_resurfaces_in_history(on) -> None:
    # g0 CSV; a SnapTrade g1 was erased (its row is gone, its interval keeps
    # its bounds and number with the id cleared); the erasure restored g0
    canary = "ERASED-1659-CANARY"
    ivs = (
        ("a1", "g0", 1, T1, T2, "publish"),
        ("a1", None, 2, T2, T3, "publish"),
        ("a1", "g0", 1, T3, None, "erasure_restore"),
    )
    gens = _chain(True)
    rows = on(gens, intervals=ivs).get("/portfolio/snapshots", headers=AUTH).json()
    text = json.dumps(rows)
    assert [r["snapshot_date"] for r in rows] == ["2026-11-20"]
    assert rows[0]["generation_ids"] == "g0"  # kept: left only by the erasure
    assert rows[0]["provenance"]["generation_ids"] == ["g0"]
    assert "None" not in rows[0]["generation_ids"] and canary not in text
    assert rows[0]["provenance"]["rolled_back_excluded"] == 0


# -- privacy ---------------------------------------------------------------------------
def test_constants_match_the_producer() -> None:
    ai_privacy = pytest.importorskip("portfolio_utils.ai_privacy")
    assert canonical.CLASSIFICATION_KEY == ai_privacy.CLASSIFICATION_KEY
    assert canonical.PRIVATE_NO_MODEL == ai_privacy.PRIVATE_NO_MODEL


def test_logs_carry_counts_and_states_only(on, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    client = on(base())
    for path in ROUTES:
        client.get(path, headers=AUTH)
    for secret in ("300", "150", "AAA", "Brokerage", "****", OWNER):
        assert secret not in caplog.text


def test_flag_off_never_imports_portfolio_utils_at_module_load() -> None:
    import ast  # noqa: PLC0415

    tree = ast.parse(Path(canonical.__file__).read_text(encoding="utf-8"))
    top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    names = [getattr(n, "module", None) or n.names[0].name for n in top]
    assert not any(str(n).startswith("portfolio_utils") for n in names)


def test_payloads_hold_no_owner_column(on) -> None:
    rows = on(base()).get("/portfolio/positions", headers=AUTH).json()
    assert "owner" not in json.dumps(rows)


# -- #1771: option endpoints follow the canonical flag ---------------------------------
OPTIONS = (
    "/portfolio/get_accounts",
    "/portfolio/get_owners",
    "/portfolio/get_snapshot_dates",
)
LEGACY_OPTIONS = (
    "get_account_options",
    "get_owner_options",
    "get_snapshot_date_options",
)
LEGACY_ACCOUNT = "Legacy Only Account"
LEGACY_DAY = "2026-10-31"


def _no_legacy_options(monkeypatch) -> None:
    for name in LEGACY_OPTIONS:
        monkeypatch.setattr(portfolio_router, name, _legacy_read)


def _values(res) -> list[str]:
    assert res.status_code == 200, res.text
    return [o["value"] for o in res.json()]


def _history() -> list[Gen]:
    return [
        Gen("a1", BROKER, [Lot("AAA", "200.00")], valid=D20, effective=False),
        Gen("a1", BROKER, [Lot("AAA", "300.00")], valid=TS, no=2),
        Gen("a2", IRA, [Lot("BBB", "100.00")], valid=D25),
    ]


def test_canonical_account_options_are_the_accounts_the_data_serves(
    on, monkeypatch
) -> None:
    client = on(base())
    _no_legacy_options(monkeypatch)
    accounts = _values(client.get("/portfolio/get_accounts", headers=AUTH))
    rows = client.get("/portfolio/positions", headers=AUTH).json()
    assert accounts == sorted({r["account_name"] for r in rows}) == [BROKER, IRA]
    for account in accounts:  # every option filters the data to some rows
        for path in ("/portfolio/positions", "/portfolio/cost_basis"):
            got = client.get(path, params={"account": account}, headers=AUTH).json()
            assert got and {r["account_name"] for r in got} == {account}, path


def test_canonical_snapshot_dates_are_the_effective_days_newest_first(
    on, monkeypatch
) -> None:
    client = on(_history())
    _no_legacy_options(monkeypatch)
    dates = _values(client.get("/portfolio/get_snapshot_dates", headers=AUTH))
    lots = client.get("/portfolio/positions", headers=AUTH).json()
    assert dates == sorted({r["snapshot_date"] for r in lots}, reverse=True)
    assert dates == ["2026-11-28", "2026-11-25"]
    # a superseded generation's day is a history point, never a holdings as-of
    history = client.get("/portfolio/snapshots", headers=AUTH).json()
    assert "2026-11-20" in {p["snapshot_date"] for p in history}
    for day in dates:  # every offered date has a snapshot in the data
        rows = client.get(
            "/portfolio/summary", params={"snapshot_date": day}, headers=AUTH
        ).json()
        assert {r["cache_state"] for r in rows} != {canonical.NO_HISTORICAL_SNAPSHOT}
        assert "symbol" in rows[0]


def test_canonical_owner_options_are_empty_as_the_owner_filter_is_refused(
    on, monkeypatch
) -> None:
    client = on(base())
    _no_legacy_options(monkeypatch)
    assert _values(client.get("/portfolio/get_owners", headers=AUTH)) == []
    res = client.get("/portfolio/positions", params={"owner": "X"}, headers=AUTH)
    assert res.status_code == 422


@pytest.mark.parametrize("path", OPTIONS)
def test_canonical_options_without_the_token_read_nothing(
    on, monkeypatch, path
) -> None:
    client = on(base())
    _no_legacy_options(monkeypatch)

    def never(*_a, **_k):
        raise AssertionError("canonical read without the owner token")

    monkeypatch.setattr(canonical, "read", never)
    monkeypatch.setattr(canonical, "history", never)
    assert client.get(path).status_code == 403  # token configured, not sent
    monkeypatch.delenv(access.TOKEN_ENV)
    assert _values(client.get(path)) == []  # no token configured: as before


@pytest.mark.parametrize("path", OPTIONS)
def test_canonical_options_unconfigured_are_503_never_legacy(monkeypatch, path) -> None:
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    _no_legacy_options(monkeypatch)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    res = TestClient(app).get(path, headers=AUTH)
    assert res.status_code == 503
    assert "PDP_READ_API_OWNER_ID" in res.json()["detail"]


def test_canonical_options_unavailable_store_is_503(monkeypatch) -> None:
    def boom():
        raise OSError("down")

    source = pm_canonical.CanonicalPositions(
        publish.SqlTarget("x", boom, "sqlite"), OWNER
    )
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    monkeypatch.setattr(pm_canonical, "from_env", lambda env=None: source)
    _no_legacy_options(monkeypatch)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    for path in OPTIONS:
        assert TestClient(app).get(path, headers=AUTH).status_code == 503, path


def test_canonical_account_options_keep_the_reader_owner_scope(
    tmp_path, monkeypatch
) -> None:
    """The store holds OWNER's accounts; a reader for another owner sees none."""
    other = "00000000-0000-4000-8000-000000000002"
    source = pm_canonical.CanonicalPositions(
        build(tmp_path, base()), other, clock=lambda: NOW
    )
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    monkeypatch.setattr(pm_canonical, "from_env", lambda env=None: source)
    monkeypatch.setattr(canonical, "_today", lambda: "2026-11-30")
    _no_legacy_options(monkeypatch)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    client = TestClient(app)
    assert _values(client.get("/portfolio/get_accounts", headers=AUTH)) == []
    assert _values(client.get("/portfolio/get_snapshot_dates", headers=AUTH)) == []
    assert BROKER not in client.get("/portfolio/positions", headers=AUTH).text


def _legacy_frames(monkeypatch) -> None:
    lots = pd.DataFrame(
        [
            {
                "symbol": "LLL",
                "account_name": LEGACY_ACCOUNT,
                "owner": "Synthetic Owner",
                "acquired": "2020-01-02",
                "term": "Long",
                "quantity": 1.0,
                "avg_cost_basis": 10.0,
                "cost_basis_total": 10.0,
                "current_value": 12.0,
                "total_gain_loss": 2.0,
                "snapshot_date": LEGACY_DAY,
            }
        ]
    )
    basket = pd.DataFrame(
        [
            {
                "snapshot_date": LEGACY_DAY,
                "symbol": "LLL",
                "total_cost_basis": 10.0,
                "total_current_value": 12.0,
                "total_gain_loss": 2.0,
                "portfolio_weight_pct": 100.0,
                "pct_return": 20.0,
            }
        ]
    )
    monkeypatch.setattr(portfolio_router, "get_positions_df", lambda **_k: lots)
    for name in ("get_portfolio_basket_df", "get_all_basket_snapshots_df"):
        monkeypatch.setattr(portfolio_router, name, lambda **_k: basket)
    monkeypatch.setattr(
        portfolio_router,
        "get_account_options",
        lambda: [{"value": LEGACY_ACCOUNT, "label": LEGACY_ACCOUNT}],
    )
    monkeypatch.setattr(
        portfolio_router,
        "get_snapshot_date_options",
        lambda: [{"value": LEGACY_DAY, "label": LEGACY_DAY}],
    )
    monkeypatch.setattr(
        portfolio_router,
        "get_owner_options",
        lambda: [{"value": "Synthetic Owner", "label": "Synthetic Owner"}],
    )

    def never(*_a, **_k):
        raise AssertionError("canonical read in legacy mode")

    monkeypatch.setattr(canonical, "read", never)
    monkeypatch.setattr(canonical, "history", never)


def _legacy_client(monkeypatch, mode: str | None) -> TestClient:
    if mode is None:  # auto with no PDP setting: the labelled legacy fallback
        monkeypatch.delenv(canonical.ENABLE_ENV, raising=False)
    else:  # explicit legacy wins even when PDP settings are present
        monkeypatch.setenv(canonical.ENABLE_ENV, mode)
        monkeypatch.setenv("PDP_PORTFOLIO_DB_HOST", "x")
    _legacy_frames(monkeypatch)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    return TestClient(app)


@pytest.mark.parametrize("mode", [None, "legacy"])
def test_legacy_options_and_data_share_the_legacy_source(monkeypatch, mode) -> None:
    client = _legacy_client(monkeypatch, mode)
    accounts = _values(client.get("/portfolio/get_accounts", headers=AUTH))
    dates = _values(client.get("/portfolio/get_snapshot_dates", headers=AUTH))
    owners = _values(client.get("/portfolio/get_owners", headers=AUTH))
    assert (accounts, dates, owners) == (
        [LEGACY_ACCOUNT],
        [LEGACY_DAY],
        ["Synthetic Owner"],
    )
    rows = client.get(
        "/portfolio/positions", params={"account": accounts[0]}, headers=AUTH
    ).json()
    assert {r["account_name"] for r in rows} == {LEGACY_ACCOUNT}
    assert {r["snapshot_date"] for r in rows} == set(dates)


@pytest.mark.parametrize("path", ROUTES)
def test_auto_without_settings_labels_legacy_rows_not_configured(
    monkeypatch, path
) -> None:
    """Same label as the advisor's default fallback (#1692)."""
    advisor = pytest.importorskip("portfolio_utils.import_wizard.advisor_canonical")
    rows = _legacy_client(monkeypatch, None).get(path, headers=AUTH).json()
    assert rows
    for row in rows:
        assert row["cache_state"] == advisor.NOT_CONFIGURED == "not_configured"
        assert row["warnings"] == "canonical_not_configured"
        assert row["state_message"] == advisor.STATUS_MESSAGES["not_configured"]
        assert canonical.CLASSIFICATION_KEY not in row  # legacy rows, as before


@pytest.mark.parametrize("path", ROUTES)
def test_explicit_legacy_rows_are_unlabelled(monkeypatch, path) -> None:
    rows = _legacy_client(monkeypatch, "legacy").get(path, headers=AUTH).json()
    assert rows
    for row in rows:
        assert not {"cache_state", "warnings", "state_message"} & set(row)
