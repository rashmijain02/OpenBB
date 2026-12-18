"""Synthetic seeded stores for the standalone harness (#1721).

The harness child process serves ``openbb_portfolio_intel`` with a throwaway
bearer token so the token-gated, store-backed widgets answer from data rather
than "blocked: the server has no token configured". This module holds the
data those widgets read, all of it synthetic: round numbers, generic names,
no real account, owner or portfolio weight.

* :func:`seed_stores` writes the backtest run store (a SQLite file) into a
  scratch directory. The driver points ``OPENBB_BACKTEST_RUN_STORE`` at it.
* :data:`app` is the widget backend with the N-PORT tables replaced by an
  in-memory synthetic copy (the real tables live in MySQL and the harness
  never touches a database).

Test-only guard: importing this module fails unless the child env carries
:data:`TEST_SWITCH_ENV` ``=1``. The driver sets it on the child only, so a
normal deployment (``serve.py``, ``widget_backend.main:app``) can never load
the seeded app or its token.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

#: Child-only switch that marks a harness run. Absent in any deployment.
TEST_SWITCH_ENV = "PI_HARNESS_TEST_MODE"
#: App path the driver hands to uvicorn.
APP_PATH = "openbb_browser_test_harness.seeded_backend:app"

_RUN_IDS = ("BT-0000000001", "BT-0000000002")


class TestSwitchError(RuntimeError):
    """Raised when seeded data is requested without the explicit test switch."""

    __test__ = False  # not a pytest class


def test_switch_on(env: dict[str, str] | None = None) -> bool:
    """Return True when the explicit harness test switch is set."""
    source = os.environ if env is None else env
    return source.get(TEST_SWITCH_ENV, "").strip() == "1"


def require_test_switch(env: dict[str, str] | None = None) -> None:
    """Refuse unless the harness test switch is on."""
    if not test_switch_on(env):
        raise TestSwitchError(
            f"seeded harness data requires {TEST_SWITCH_ENV}=1; it is test-only "
            "and never available in a normal deployment"
        )


# ---------------------------------------------------------------------------
# Backtest run store (synthetic)
# ---------------------------------------------------------------------------


def seed_backtest_store(path: Path) -> None:
    """Write two synthetic runs, a walk-forward and a CPCV validation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    # Schema comes from the real store so a column change fails loudly here.
    run_store = __import__("openbb_backtest.run_store", fromlist=["_SCHEMA"])
    conn = sqlite3.connect(path)
    try:
        with conn:
            for statement in run_store._SCHEMA:  # noqa: SLF001
                conn.execute(statement)
            for index, run_id in enumerate(_RUN_IDS):
                metrics = {
                    "cagr": 0.1,
                    "volatility": 0.2,
                    "max_drawdown": -0.1,
                    "sharpe": 1.0 if index == 0 else 0.5,
                }
                conn.execute(
                    "INSERT INTO bt_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        f"2025-01-0{index + 1}T00:00:00+00:00",
                        "synthetic_momentum" if index == 0 else "synthetic_meanrev",
                        "reviewed",
                        "synthetic",
                        "synthetic",
                        "2024-01-01",
                        "2024-12-31",
                        2,
                        "100000",
                        json.dumps({"SYN1": "adjusted", "SYN2": "adjusted"}),
                        json.dumps(metrics, sort_keys=True),
                        "0" * 64,
                    ),
                )
                conn.executemany(
                    "INSERT INTO bt_equity VALUES (?,?,?,?)",
                    [
                        (run_id, seq, f"2024-0{seq + 1}-01", str(100000 + seq * 1000))
                        for seq in range(4)
                    ],
                )
            thresholds = json.dumps({"pbo_max": 0.5, "dsr_min": 0.95})
            conn.execute(
                "INSERT INTO bt_validations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _RUN_IDS[0],
                    "wfo",
                    "2025-01-03T00:00:00+00:00",
                    0.25,
                    0.5,
                    None,
                    2.0,
                    0.75,
                    "pass",
                    thresholds,
                    None,
                    None,
                    None,
                ),
            )
            conn.execute(
                "INSERT INTO bt_validations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _RUN_IDS[0],
                    "cpcv",
                    "2025-01-04T00:00:00+00:00",
                    0.25,
                    0.5,
                    None,
                    2.0,
                    0.75,
                    "pass",
                    thresholds,
                    4,
                    2,
                    0.0,
                ),
            )
            conn.executemany(
                "INSERT INTO bt_folds VALUES (?,?,?,?,?,?)",
                [(_RUN_IDS[0], "wfo", i, None, 1.0, 0.5) for i in range(3)]
                + [(_RUN_IDS[0], "cpcv", i, i % 3, 1.0, 0.5) for i in range(6)],
            )
    finally:
        conn.close()


def seed_stores(directory: Path) -> dict[str, str]:
    """Seed every synthetic store under ``directory``; return the child env."""
    store = directory / "runs.sqlite"
    seed_backtest_store(store)
    return {"OPENBB_BACKTEST_RUN_STORE": str(store)}


# ---------------------------------------------------------------------------
# N-PORT (synthetic in-memory tables behind the fund_holdings read seam)
# ---------------------------------------------------------------------------

_NPORT_SCHEMA = (
    "CREATE TABLE sec_nport_filings (series_id TEXT, accession_number TEXT, "
    "report_date TEXT, is_amendment INTEGER, filing_date TEXT)",
    "CREATE TABLE sec_nport_holdings (accession_number TEXT, ticker TEXT, "
    "pct_nav REAL, value_usd REAL)",
    "CREATE TABLE sec_nport_fund_map (series_id TEXT, ticker TEXT, fund_name TEXT)",
)
#: (series, accession, fund ticker, fund name, pct_nav, value_usd)
_NPORT_FUNDS = (
    ("S0000000001", "0000000000-25-000001", "SYNA", "Synthetic Fund A", 5.0, 5e6),
    ("S0000000002", "0000000000-25-000002", "SYNB", "Synthetic Fund B", 2.5, 2.5e6),
)
_NPORT_SYMBOLS = ("AAPL", "MSFT", "SYN1")


def _nport_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    for statement in _NPORT_SCHEMA:
        conn.execute(statement)
    for series, accession, ticker, name, pct, value in _NPORT_FUNDS:
        conn.execute(
            "INSERT INTO sec_nport_filings VALUES (?,?,?,?,?)",
            (series, accession, "2024-12-31", 0, "2025-02-28"),
        )
        conn.execute(
            "INSERT INTO sec_nport_fund_map VALUES (?,?,?)", (series, ticker, name)
        )
        for symbol in _NPORT_SYMBOLS:
            conn.execute(
                "INSERT INTO sec_nport_holdings VALUES (?,?,?,?)",
                (accession, symbol, pct, value),
            )
    conn.row_factory = sqlite3.Row
    return conn


def make_nport_query():
    """Return a ``fund_holdings._query`` replacement over synthetic tables."""
    conn = _nport_connection()

    def query(sql: str, params: tuple = ()) -> list[dict]:
        cursor = conn.execute(re.sub(r"%s", "?", sql), tuple(params))
        return [dict(row) for row in cursor.fetchall()]

    return query


def build_app():
    """Import the widget backend and swap in the synthetic N-PORT tables."""
    require_test_switch()
    # pylint: disable=import-outside-toplevel
    from openbb_portfolio_intel.widget_backend import fund_holdings, ops_health
    from openbb_portfolio_intel.widget_backend.main import app as backend_app

    fund_holdings._query = make_nport_query()  # noqa: SLF001
    # The ops health widgets probe live providers, the cache database and MCP
    # servers. The harness never reaches outside the process, so they keep
    # answering "blocked" (no token from their point of view).
    ops_health.authorized = lambda request: False
    return backend_app


def __getattr__(name: str):
    """Lazy ``app`` so importing the helpers does not build the backend."""
    if name == "app":
        return build_app()
    raise AttributeError(name)
