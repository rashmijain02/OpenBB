"""Fund holdings (N-PORT), ETF overlap and alert rules (#1513, AC-22).

Synthetic only: the N-PORT tables live in an in-memory SQLite database that
stands in for the fmp_cached MySQL connection, look-through holdings and
positions are monkeypatched seams. Nothing opens MySQL, SEC or FMP.
"""

# pylint: disable=redefined-outer-name,protected-access
from __future__ import annotations

import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
from openbb_portfolio_intel.analytics.alerts import TriggerType
from openbb_portfolio_intel.widget_backend import _shared, account_scope, fund_holdings
from openbb_portfolio_intel.widget_backend.main import app

TOKEN = "fund-holdings-test-token"  # noqa: S105  # nosec B105 - synthetic
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = ("/pi/nport", "/pi/etf_overlap", "/pi/alert_rules")
SCOPE = {"owner": "Owner One"}

# --- synthetic N-PORT tables ----------------------------------------------

_DDL = (
    "CREATE TABLE sec_nport_filings (accession_number TEXT PRIMARY KEY, cik TEXT,"
    " series_id TEXT, class_id TEXT, report_date TEXT, filing_date TEXT,"
    " is_amendment INTEGER DEFAULT 0, source TEXT, ingested_at TEXT)",
    "CREATE TABLE sec_nport_holdings (accession_number TEXT, holding_key TEXT,"
    " issuer_name TEXT, ticker TEXT, cusip TEXT, isin TEXT, units REAL,"
    " value_usd REAL, pct_nav REAL, PRIMARY KEY (accession_number, holding_key))",
    "CREATE TABLE sec_nport_fund_map (ticker TEXT, cik TEXT, series_id TEXT,"
    " fund_name TEXT, is_etf INTEGER, is_uit INTEGER, source TEXT, updated_at TEXT)",
)

FILINGS = [
    # series S1: an older filing and the latest one; only the latest counts.
    ("A0", "0000000001", "S1", "2026-03-31", "2026-05-20", 0),
    ("A1", "0000000001", "S1", "2026-06-30", "2026-08-20", 0),
    # series S2: an original and an amendment for the same period; the
    # amendment wins even over a later-stamped original (nport_index L11).
    ("A2", "0000000002", "S2", "2026-06-30", "2026-08-30", 0),
    ("A2A", "0000000002", "S2", "2026-06-30", "2026-08-29", 1),
    # series S3: holds something else only.
    ("A3", "0000000003", "S3", "2026-06-30", "2026-08-22", 0),
    # series S4: no fund map row (labelled by its series id).
    ("A4", "0000000004", "S4", "2026-06-30", "2026-08-23", 0),
    # series S5: held NVDX in Q1, sold it before its latest filing.
    ("A5A", "0000000005", "S5", "2026-03-31", "2026-05-21", 0),
    ("A5B", "0000000005", "S5", "2026-06-30", "2026-08-24", 0),
]
HOLDINGS = [
    ("A0", "h1", "Synthetic Chips Corp", "NVDX", 5.0, 80_000_000_000),
    ("A1", "h1", "Synthetic Chips Corp", "NVDX", 6.1, 98_200_000_000),
    ("A1", "h2", "Synthetic Bank", "BNKX", 1.0, 1_000_000),
    ("A2", "h1", "Synthetic Chips Corp", "NVDX", 12.0, 9_000_000_000),
    ("A2A", "h1", "Synthetic Chips Corp", "NVDX", 14.2, 10_300_000_000),
    ("A3", "h1", "Synthetic Bank", "BNKX", 2.0, 2_000_000),
    ("A4", "h1", "Synthetic Chips Corp", "NVDX", 3.1, 640_000_000),
    ("A5A", "h1", "Synthetic Chips Corp", "NVDX", 1.5, 10_000_000),
    ("A5B", "h1", "Synthetic Bank", "BNKX", 1.0, 1_000_000),
]
FUND_MAP = [
    ("VTIX", "0000000001", "S1", "Synthetic Total Market ETF"),
    ("TECHX", "0000000002", "S2", "Synthetic Tech ETF"),
    ("BNDX", "0000000003", "S3", "Synthetic Bank ETF"),
    ("OLDX", "0000000005", "S5", "Synthetic Rotation Fund"),
]


_NOTE_KEYS = (
    "fund",
    "fund_ticker",
    "weight_pct",
    "value_usd_m",
    "period",
    "state",
    "note",
)


def _sqlite_query(conn: sqlite3.Connection):
    def query(sql: str, params: tuple = ()) -> list[dict]:
        cur = conn.execute(sql.replace("%s", "?"), tuple(params))
        cols = [c[0] for c in cur.description or ()]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    return query


@pytest.fixture
def nport_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    for ddl in _DDL:
        conn.execute(ddl)
    conn.executemany(
        "INSERT INTO sec_nport_filings (accession_number, cik, series_id,"
        " report_date, filing_date, is_amendment) VALUES (?,?,?,?,?,?)",
        FILINGS,
    )
    conn.executemany(
        "INSERT INTO sec_nport_holdings (accession_number, holding_key,"
        " issuer_name, ticker, pct_nav, value_usd) VALUES (?,?,?,?,?,?)",
        HOLDINGS,
    )
    conn.executemany(
        "INSERT INTO sec_nport_fund_map (ticker, cik, series_id, fund_name)"
        " VALUES (?,?,?,?)",
        FUND_MAP,
    )
    monkeypatch.setattr(fund_holdings, "_query", _sqlite_query(conn))
    yield conn
    conn.close()


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(_shared, "_AUTH_MODE", "required")
    monkeypatch.delenv(account_scope.PRINCIPAL_ENV, raising=False)
    monkeypatch.setattr(account_scope, "load_positions", lambda: list(POSITIONS))
    monkeypatch.setattr(fund_holdings, "_etf_cache_rows", lambda s: [])
    monkeypatch.setattr(fund_holdings, "_nport_rows", lambda s: [])
    monkeypatch.setattr(fund_holdings, "_fund_map_has", lambda s: False)
    return TestClient(app)


def _get(client: TestClient, route: str, **params) -> list[dict]:
    resp = client.get(route, params=params, headers=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- token gate ------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_403_without_or_with_a_wrong_token(wired, nport_db, route):
    assert wired.get(route).status_code == 403
    bad = {"Authorization": "Bearer nope"}
    assert wired.get(route, headers=bad).status_code == 403
    assert wired.get(route, headers=AUTH).status_code == 200


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_blocked_without_a_server_token(monkeypatch, route):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", "")

    def _boom(*_a, **_k):
        raise AssertionError("no data may be read when blocked")

    monkeypatch.setattr(fund_holdings, "_query", _boom)
    monkeypatch.setattr(account_scope, "load_positions", _boom)
    rows = TestClient(app).get(route, params={"symbol": "NVDX"}).json()
    assert len(rows) == 1
    assert rows[0]["state"] == "unavailable"
    assert "blocked" in rows[0]["note"]


# --- N-PORT: funds reporting a symbol ---------------------------------------


def test_nport_lists_the_fixture_funds_from_their_latest_filing(wired, nport_db):
    rows = _get(wired, "/pi/nport", symbol="nvdx", as_of="2026-12-01")
    got = [(r["fund_ticker"], r["fund"], r["weight_pct"]) for r in rows]
    # S2's amendment (14.2) supersedes its original (12.0); S1 uses A1, not
    # the older A0; S4 has no fund map row; S5 sold before its latest filing.
    assert got == [
        ("TECHX", "Synthetic Tech ETF", 14.2),
        ("VTIX", "Synthetic Total Market ETF", 6.1),
        (None, "Series S4", 3.1),
    ]
    assert rows[0]["value_usd_m"] == pytest.approx(10_300)
    assert rows[0]["period"] == "2026-06-30"
    assert all(r["state"] == "stale" for r in rows)  # 154 days after period end


def test_nport_honours_as_of(wired, nport_db):
    rows = _get(wired, "/pi/nport", symbol="NVDX", as_of="2026-05-01")
    got = {(r["fund_ticker"], r["weight_pct"]) for r in rows}
    assert got == {("VTIX", 5.0), ("OLDX", 1.5)}


def test_nport_empty_tables_say_no_data_ingested_yet(wired, nport_db):
    for table in ("sec_nport_holdings", "sec_nport_filings"):
        nport_db.execute(f"DELETE FROM {table}")  # noqa: S608  # nosec B608
    rows = _get(wired, "/pi/nport", symbol="NVDX")
    assert [{k: r[k] for k in _NOTE_KEYS} for r in rows] == [
        {
            "fund": None,
            "fund_ticker": None,
            "weight_pct": None,
            "value_usd_m": None,
            "period": None,
            "state": "unavailable",
            "note": "no N-PORT data ingested yet",
        }
    ]


def test_nport_symbol_not_reported_is_none_not_zero(wired, nport_db):
    rows = _get(wired, "/pi/nport", symbol="ZZZX")
    assert len(rows) == 1 and rows[0]["weight_pct"] is None
    assert rows[0]["state"] == "none"
    assert "no ingested fund reports ZZZX" in rows[0]["note"]


def test_nport_missing_tables_are_unavailable(wired, monkeypatch):
    def _down(*_a, **_k):
        raise RuntimeError("Table 'x.sec_nport_holdings' doesn't exist")

    monkeypatch.setattr(fund_holdings, "_query", _down)
    rows = _get(wired, "/pi/nport", symbol="NVDX")
    assert rows[0]["state"] == "unavailable"
    assert rows[0]["note"] == "the N-PORT tables are not available"
    assert "exist" not in str(rows)


def test_nport_without_symbol_asks_for_one(wired, nport_db):
    rows = _get(wired, "/pi/nport")
    assert rows[0]["state"] == "unavailable" and "symbol" in rows[0]["note"]


@pytest.mark.parametrize(
    "params",
    [{"symbol": "NV DX"}, {"symbol": "X" * 20}, {"symbol": "NVDX", "as_of": "12/01"}],
)
def test_nport_bad_params_are_400(wired, nport_db, params):
    assert wired.get("/pi/nport", params=params, headers=AUTH).status_code == 400


# --- ETF overlap -----------------------------------------------------------

POSITIONS = [
    {
        "account_name": "Synthetic A",
        "owner": "Owner One",
        "symbol": "AAAX",
        "description": "AAA TOTAL MARKET ETF",
        "current_value": 6000,
        "snapshot_date": "2026-12-04",
    },
    {
        "account_name": "Synthetic A",
        "owner": "Owner One",
        "symbol": "BBBX",
        "description": "BBB GROWTH ETF",
        "current_value": 3000,
        "snapshot_date": "2026-12-04",
    },
    {
        "account_name": "Synthetic A",
        "owner": "Owner One",
        "symbol": "NVDX",
        "description": "SYNTHETIC CHIPS CORP",
        "current_value": 1000,
        "snapshot_date": "2026-12-04",
    },
    {
        "account_name": "Synthetic B",
        "owner": "Owner Two",
        "symbol": "CCCX",
        "description": "CCC INDEX FUND",
        "current_value": 500,
        "snapshot_date": "2026-12-04",
    },
]
# Both sources report percent.
AAAX = [
    {"symbol": "X", "name": "X Corp", "weight": 50.0},
    {"symbol": "Y", "name": "Y Corp", "weight": 30.0},
    {"symbol": "Z", "name": "Z Corp", "weight": 20.0},
]
BBBX = [
    {"symbol": "X", "name": "X Corp", "weight": 20.0},
    {"symbol": "Y", "name": "Y Corp", "weight": 50.0},
    {"symbol": "W", "name": "W Corp", "weight": 30.0},
]


@pytest.fixture
def lookthrough(wired, monkeypatch):
    cache = {"AAAX": AAAX}
    nport = {"BBBX": BBBX}
    monkeypatch.setattr(fund_holdings, "_etf_cache_rows", lambda s: cache.get(s, []))
    monkeypatch.setattr(fund_holdings, "_nport_rows", lambda s: nport.get(s, []))
    return wired


def test_overlap_of_two_synthetic_etfs_equals_the_hand_value(lookthrough):
    rows = _get(lookthrough, "/pi/etf_overlap", **SCOPE)
    # Hand value: min(.5,.2) on X + min(.3,.5) on Y = .2 + .3 = .5 (W, Z unshared).
    assert len(rows) == 1
    row = rows[0]
    assert row["pair"] == "AAAX / BBBX"
    assert row["overlap_pct"] == pytest.approx(50.0)
    assert row["shared"] == 2
    assert row["top_shared"] == "Y Corp, X Corp"
    assert row["weight_a_pct"] == pytest.approx(60.0)
    assert row["weight_b_pct"] == pytest.approx(30.0)
    assert row["state"] == "known"
    assert row["source"] == "etf_holdings cache / sec_nport index"


def test_overlap_with_a_fund_without_lookthrough_is_unknown_not_zero(
    lookthrough, monkeypatch
):
    positions = [dict(p, owner="Owner One") for p in POSITIONS]
    monkeypatch.setattr(account_scope, "load_positions", lambda: positions)
    rows = _get(lookthrough, "/pi/etf_overlap", **SCOPE)
    by_pair = {r["pair"]: r for r in rows}
    assert set(by_pair) == {"AAAX / BBBX", "AAAX / CCCX", "BBBX / CCCX"}
    unknown = by_pair["AAAX / CCCX"]
    assert unknown["overlap_pct"] is None and unknown["state"] == "unknown"
    assert "no look-through holdings for CCCX" in unknown["note"]
    assert rows[-1]["state"] == "unknown"  # known pairs sort first
    assert "NVDX" not in str(rows)  # a single stock is not a fund


def test_overlap_lower_bound_when_holdings_are_truncated(lookthrough, monkeypatch):
    partial = [{"symbol": "X", "name": "X Corp", "weight": 50.0}]
    monkeypatch.setattr(
        fund_holdings,
        "_nport_rows",
        lambda s: partial if s == "BBBX" else [],
    )
    row = _get(lookthrough, "/pi/etf_overlap", **SCOPE)[0]
    assert row["overlap_pct"] == pytest.approx(50.0)
    assert row["state"] == "partial"
    assert "lower bound" in row["note"]


def test_tiny_overlap_is_a_lower_bound_never_scaled_up(lookthrough, monkeypatch):
    # A holds X at 1% (percent form); B is X 50 / Y 50. Overlap <= 1%.
    monkeypatch.setattr(
        fund_holdings,
        "_etf_cache_rows",
        lambda s: [{"symbol": "X", "weight": 1.0}] if s == "AAAX" else [],
    )
    monkeypatch.setattr(
        fund_holdings,
        "_nport_rows",
        lambda s: (
            [{"symbol": "X", "weight": 50.0}, {"symbol": "Y", "weight": 50.0}]
            if s == "BBBX"
            else []
        ),
    )
    row = _get(lookthrough, "/pi/etf_overlap", **SCOPE)[0]
    assert row["overlap_pct"] <= 1.0
    assert row["state"] == "partial" and "lower bound" in row["note"]


def test_low_coverage_is_partial_not_unknown(lookthrough, monkeypatch):
    low = [{"symbol": "X", "weight": 10.0}, {"symbol": "Y", "weight": 20.0}]
    monkeypatch.setattr(
        fund_holdings, "_nport_rows", lambda s: low if s == "BBBX" else []
    )
    row = _get(lookthrough, "/pi/etf_overlap", **SCOPE)[0]
    assert row["state"] == "partial" and row["overlap_pct"] is not None
    assert "lower bound" in row["note"] and "BBBX" in row["note"]


def test_normalize_weights_always_divides_by_100():
    got, reason = fund_holdings.normalize_weights(
        [{"symbol": "A", "weight": 0.5}, {"symbol": "B", "weight": 100.0}]
    )
    assert reason == ""
    assert got == {"A": pytest.approx(0.005), "B": pytest.approx(1.0)}
    assert fund_holdings.normalize_weights([{"symbol": "A", "weight": 0}])[0] == {}


def test_overlap_fund_map_marks_a_fund_without_data(lookthrough, monkeypatch):
    monkeypatch.setattr(fund_holdings, "_fund_map_has", lambda s: s == "NVDX")
    pairs = {r["pair"] for r in _get(lookthrough, "/pi/etf_overlap", **SCOPE)}
    assert "AAAX / NVDX" in pairs


def test_overlap_needs_two_funds(lookthrough):
    rows = _get(lookthrough, "/pi/etf_overlap", owner="Owner Two")
    assert len(rows) == 1 and rows[0]["overlap_pct"] is None
    assert rows[0]["state"] == "none"
    assert "1 fund" in rows[0]["note"]


def test_overlap_without_a_scope_is_unavailable(lookthrough):
    rows = _get(lookthrough, "/pi/etf_overlap")
    assert rows[0]["state"] == "unavailable" and rows[0]["overlap_pct"] is None


def test_overlap_unknown_owner_is_403(lookthrough):
    resp = lookthrough.get("/pi/etf_overlap", params={"owner": "Nobody"}, headers=AUTH)
    assert resp.status_code == 403


def test_overlap_logs_counts_only(lookthrough, caplog):
    caplog.set_level("INFO", logger=fund_holdings.__name__)
    _get(lookthrough, "/pi/etf_overlap", **SCOPE)
    text = caplog.text
    assert "funds=" in text
    for secret in ("AAAX", "BBBX", "Owner One", "Synthetic A"):
        assert secret not in text


# --- alert rules -----------------------------------------------------------


def test_alert_rules_list_the_engine_rules_read_only(wired):
    rows = _get(wired, "/pi/alert_rules")
    assert [r["rule_id"] for r in rows] == [t.value for t in TriggerType]
    insider = next(r for r in rows if r["rule_id"] == "insider_open_market_buy")
    assert insider["threshold"] == "open-market buy >= $100,000"
    assert insider["enabled"] == "yes"
    for row in rows:
        assert row["last_fired"] is None
        assert row["last_fired_state"] == "unknown"
        assert "no alert firing log" in row["note"]


def test_alert_rules_have_no_write_route():
    writes = [
        r
        for r in app.routes
        if "alert_rules" in getattr(r, "path", "")
        and set(getattr(r, "methods", ())) - {"GET", "HEAD"}
    ]
    assert not writes


def test_nport_sql_is_bounded_parameterised_and_picks_latest_in_sql(
    wired, nport_db, monkeypatch
):
    seen: list[tuple[str, tuple]] = []
    real = fund_holdings._query

    def spy(sql, params=()):
        seen.append((sql, tuple(params)))
        return real(sql, params)

    monkeypatch.setattr(fund_holdings, "_query", spy)
    _get(wired, "/pi/nport", symbol="NVDX", as_of="2026-12-01")
    sql, params = seen[0]
    assert "MAX(report_date)" in sql and "LIMIT %s" in sql
    assert "NVDX" not in sql and "NVDX" in params
    assert params[-1] == fund_holdings.MAX_FUNDS_PER_SYMBOL * 4
    assert len(seen) == 2  # candidates, fund names (no per-series scan)


def test_nport_amendment_without_the_name_beats_the_original(wired, nport_db):
    nport_db.execute(
        "INSERT INTO sec_nport_filings (accession_number, cik, series_id,"
        " report_date, filing_date, is_amendment) VALUES"
        " ('A4A','0000000004','S4','2026-06-30','2026-08-25',1)"
    )
    nport_db.execute(
        "INSERT INTO sec_nport_holdings (accession_number, holding_key, ticker,"
        " pct_nav) VALUES ('A4A','h9','OTHR',1.0)"
    )
    rows = _get(wired, "/pi/nport", symbol="NVDX")
    assert all("S4" not in str(r["fund"]) for r in rows)
