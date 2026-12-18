"""Synthetic seeded stores for the standalone harness (#1721).

The harness child process serves ``openbb_portfolio_intel`` with a throwaway
bearer token so the token-gated, store-backed widgets answer from data rather
than "blocked: the server has no token configured". This module holds the
data those widgets read, all of it synthetic: round numbers, generic names,
no real account, owner or portfolio weight.

* :func:`seed_stores` writes the backtest run store (a SQLite file) into a
  scratch directory. The driver points ``OPENBB_BACKTEST_RUN_STORE`` at it.
* :func:`seed_stores` also writes a synthetic fmp_trading intraday session
  journal and alert store (#1746), and the techtrade watchlist snapshots
  (a SQLite snapshot store) the ``tt-watchlist-*`` widgets read.
* :data:`app` is the widget backend with the N-PORT tables replaced by an
  in-memory synthetic copy (the real tables live in MySQL and the harness
  never touches a database), a synthetic household for ETF overlap with
  synthetic fund holdings, and the watchlist freshness clock pinned to the
  seeded session so fixtures stay deterministic.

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
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

#: Child-only switch that marks a harness run. Absent in any deployment.
TEST_SWITCH_ENV = "PI_HARNESS_TEST_MODE"
#: App path the driver hands to uvicorn.
APP_PATH = "openbb_browser_test_harness.seeded_backend:app"

_RUN_IDS = ("BT-0000000001", "BT-0000000002")

#: The one synthetic trading session every seeded store is about (an XNYS day).
SEEDED_SESSION = date(2025, 1, 2)
#: Instant the seeded snapshots were "computed" (after that session's close).
SEEDED_AT = datetime(2025, 1, 2, 22, 0, tzinfo=timezone.utc)
#: Synthetic household the ETF overlap story step selects (#1746).
SYNTHETIC_OWNER = "synthetic-household"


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


# ---------------------------------------------------------------------------
# Intraday paper session journal and alert store (synthetic, #1746)
# ---------------------------------------------------------------------------

_SESSION_ID = "s" + SEEDED_SESSION.strftime("%Y%m%d") + "143000"


def _event(minute: int, event_type: str, **payload: Any) -> dict[str, Any]:
    ts = datetime(2025, 1, 2, 14, 30 + minute, tzinfo=timezone.utc)
    return {
        "schema_version": 1,
        "ts": ts.isoformat(),
        "session_id": _SESSION_ID,
        "event_type": event_type,
        "payload": payload,
    }


def _order(minute: int, symbol: str, side: str, intent: str) -> dict[str, Any]:
    ref = f"{symbol}-{minute}"
    return _event(
        minute,
        "order",
        order_ref=ref,
        symbol=symbol,
        side=side,
        qty="100",
        intent=intent,
    )


def _fill(minute: int, symbol: str, side: str, price: str) -> dict[str, Any]:
    return _event(
        minute,
        "fill",
        order_ref=f"{symbol}-{minute}",
        symbol=symbol,
        side=side,
        fill_price=price,
        fill_qty="100",
        commission="1",
    )


def journal_events() -> list[dict[str, Any]]:
    """One paper session: two entries, a stop-out, a G5 veto and an alert."""
    return [
        _event(0, "session_start", date=SEEDED_SESSION.isoformat()),
        _order(1, "SYN1", "buy", "entry"),
        _fill(1, "SYN1", "buy", "50"),
        _order(2, "SYN2", "buy", "entry"),
        _fill(2, "SYN2", "buy", "20"),
        _event(
            3,
            "veto",
            reason_code="G5",
            gate="sector_cap",
            reason="sector Synthetic at cap 2/2",
            plan_symbol="SYN3",
            plan_intent="OPEN_LONG",
        ),
        _event(
            4,
            "alert",
            alert_id="alert-1",
            symbol="SYN1",
            condition="price crosses up 50",
            context={},
        ),
        _order(5, "SYN2", "sell", "exit_stop"),
        _fill(5, "SYN2", "sell", "19"),
        _event(6, "session_end", realized_pnl="-100"),
    ]


def seed_intraday_journal(root: Path) -> None:
    """Write the synthetic session journal under ``root`` (NDJSON)."""
    root.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(event, sort_keys=True) for event in journal_events()]
    (root / f"{_SESSION_ID}.ndjson").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def seed_alert_store(state_dir: Path) -> None:
    """Write two synthetic alerts: one armed (fired once), one inactive."""
    state_dir.mkdir(parents=True, exist_ok=True)
    created = "2025-01-02T14:00:00+00:00"
    alerts = [
        {
            "id": "alert-1",
            "spec": {
                "kind": "price_threshold",
                "symbol": "SYN1",
                "crosses": "up",
                "price": "50",
            },
            "created_at": created,
            "is_active": True,
            "fired_count": 1,
        },
        {
            "id": "alert-2",
            "spec": {
                "kind": "percent_change",
                "symbol": "SYN2",
                "threshold_pct": 5.0,
                "window": "session",
            },
            "created_at": created,
            "is_active": False,
            "fired_count": 0,
        },
    ]
    (state_dir / "alerts.json").write_text(
        json.dumps(alerts, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Watchlist snapshots (synthetic techtrade.watchlist / .watchlistset, #1746)
# ---------------------------------------------------------------------------

#: (symbol, score, direction, votes as (family, name, vote, weight))
_WATCHLIST = (
    ("SYN1", 0.5, "long", (("trend", "ema", 1.0, 1.0), ("momentum", "rsi", 0.0, 1.0))),
    ("SYN2", -0.5, "short", (("trend", "ema", -1.0, 1.0), ("volume", "obv", 0.0, 1.0))),
)


def _watchlist_payload(symbol: str, score: float, direction: str, votes) -> dict:
    vote_rows = [
        {"family": f, "name": n, "vote": v, "weight": w} for f, n, v, w in votes
    ]
    return {
        "rows": [
            {
                "symbol": symbol,
                "as_of": SEEDED_SESSION.isoformat(),
                "score": score,
                "direction": direction,
                "long_votes": sum(1 for r in vote_rows if r["vote"] > 0),
                "short_votes": sum(1 for r in vote_rows if r["vote"] < 0),
                "flat_votes": sum(1 for r in vote_rows if r["vote"] == 0),
                "votes": vote_rows,
            }
        ],
        "symbol": symbol,
        "as_of_session": SEEDED_SESSION.isoformat(),
        "exchange_calendar": "XNYS",
        "preset": "trend_follow",
    }


def seed_watchlist_store(path: Path) -> None:
    """Write LIVE watchlist snapshots through the real snapshot store."""
    # pylint: disable=import-outside-toplevel
    from openbb_techtrade.snapshot.registry import DEFAULT_DATASET_REGISTRY
    from openbb_techtrade.snapshot.store import SnapshotStatus, SqliteSnapshotStore
    from openbb_techtrade.snapshot.watchlist import (
        WATCHLIST_DATASET,
        WATCHLIST_SET_DATASET,
        WATCHLIST_SET_KEY,
        ResolvedWatchlist,
        WatchlistEntry,
        WatchlistSetAdapter,
        watchlist_entity_key,
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    manifest = WatchlistSetAdapter(
        ResolvedWatchlist(
            entries=tuple(
                WatchlistEntry(sym, ("synthetic",)) for sym, *_ in _WATCHLIST
            ),
            source="owner_config",
        )
    ).compute(WATCHLIST_SET_KEY, SEEDED_SESSION)
    snapshots = [
        (WATCHLIST_SET_DATASET, WATCHLIST_SET_KEY, manifest.payload),
        *(
            (WATCHLIST_DATASET, watchlist_entity_key(row[0]), _watchlist_payload(*row))
            for row in _WATCHLIST
        ),
    ]
    store = SqliteSnapshotStore(path)
    try:
        for index, (dataset, key, payload) in enumerate(snapshots):
            run_id = f"harness-seed-{index}"
            store.stage(
                dataset,
                key,
                SEEDED_SESSION,
                run_id,
                payload,
                status=SnapshotStatus.OK,
                row_count=len(payload["rows"]),
                engine_version="harness-seed",
                payload_schema_version="1",
            )
            definition = DEFAULT_DATASET_REGISTRY.require(dataset)
            result = store.validate(
                dataset,
                key,
                SEEDED_SESSION,
                run_id,
                lambda row, d=definition: d.validator(row, None),
            )
            if not result.ok or not store.promote(dataset, key, SEEDED_SESSION, run_id):
                raise RuntimeError(f"seeded watchlist snapshot refused: {dataset}")
    finally:
        store.close()
    # ``created_at`` is the wall clock of the write; pin it so fixtures hold.
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute(
                "UPDATE pi_eod_snapshot SET created_at = ?",
                (SEEDED_AT.isoformat(timespec="microseconds"),),
            )
    finally:
        conn.close()


def seed_stores(directory: Path) -> dict[str, str]:
    """Seed every synthetic store under ``directory``; return the child env."""
    store = directory / "runs.sqlite"
    seed_backtest_store(store)
    journals = directory / "journals"
    seed_intraday_journal(journals)
    alert_state = directory / "fmp_trading"
    seed_alert_store(alert_state)
    snapshots = directory / "snapshot.db"
    seed_watchlist_store(snapshots)
    return {
        "OPENBB_BACKTEST_RUN_STORE": str(store),
        "PI_INTRADAY_JOURNAL_ROOT": str(journals),
        "OPENBB_FMP_TRADING_STATE_DIR": str(alert_state),
        "PI_SNAPSHOT_DB": str(snapshots),
    }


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


# ---------------------------------------------------------------------------
# ETF overlap (synthetic household and fund holdings, #1746)
# ---------------------------------------------------------------------------

#: Synthetic positions of :data:`SYNTHETIC_OWNER`: two funds and one stock.
SYNTHETIC_POSITIONS = (
    ("SYNA", "Synthetic Fund A ETF", 60000),
    ("SYNB", "Synthetic Fund B ETF", 30000),
    ("SYN1", "Synthetic Company 1", 10000),
)
#: Look-through holdings per synthetic fund: (symbol, name, weight percent).
SYNTHETIC_FUND_HOLDINGS = {
    "SYNA": (
        ("SYN1", "Synthetic Company 1", 50.0),
        ("SYN2", "Synthetic Company 2", 30.0),
        ("SYN3", "Synthetic Company 3", 20.0),
    ),
    "SYNB": (
        ("SYN1", "Synthetic Company 1", 40.0),
        ("SYN2", "Synthetic Company 2", 10.0),
        ("SYN4", "Synthetic Company 4", 50.0),
    ),
}


def synthetic_position_rows() -> list[dict[str, Any]]:
    """``Portfolio_Positions``-shaped rows for the synthetic household."""
    return [
        {
            "account_name": "synthetic-account-1",
            "owner": SYNTHETIC_OWNER,
            "symbol": symbol,
            "description": description,
            "current_value": value,
            "snapshot_date": SEEDED_SESSION.isoformat(),
        }
        for symbol, description, value in SYNTHETIC_POSITIONS
    ]


def synthetic_fund_rows(symbol: str) -> list[dict[str, Any]]:
    """Return the fund's synthetic holdings, shaped like etf_holdings cache rows."""
    return [
        {"symbol": held, "name": name, "weight": weight}
        for held, name, weight in SYNTHETIC_FUND_HOLDINGS.get(symbol.upper(), ())
    ]


class SyntheticScope:
    """``account_scope`` for the ETF overlap route, over synthetic positions.

    Delegates every name to the real module except :meth:`resolve_scope`,
    which resolves the owner/account scope from :func:`synthetic_position_rows`
    instead of the positions store (the harness has no portfolio-api, and its
    backend runs ``loopback-dev``). Unknown scopes answer 403 as the real
    resolver does.
    """

    def __init__(self, module: Any) -> None:
        self._module = module

    def __getattr__(self, name: str) -> Any:
        """Delegate every other name to the real module."""
        return getattr(self._module, name)

    def resolve_scope(  # pylint: disable=unused-argument
        self, request: Any, account_id: str = "demo", owner: str = "", account: str = ""
    ) -> Any:
        """Resolve the scope's weights from the synthetic positions."""
        # pylint: disable=import-outside-toplevel
        from fastapi import HTTPException
        from openbb_portfolio_intel.basket_resolver import (
            ScopeNotAuthorizedError,
            scope_weights,
        )

        try:
            weights = scope_weights(
                synthetic_position_rows(),
                owner=owner.strip(),
                accounts=frozenset({account.strip()}) if account.strip() else None,
            )
        except ScopeNotAuthorizedError as exc:
            raise HTTPException(
                status_code=403, detail=self._module.FORBIDDEN_DETAIL
            ) from exc
        return self._module.Resolved(weights=weights)


def _pin_watchlist_clock(endpoints: Any) -> None:
    """Judge watchlist freshness at :data:`SEEDED_AT`, not the wall clock."""
    # pylint: disable=protected-access,unused-argument
    original = endpoints._watchlist_freshness  # noqa: SLF001

    def freshness(snapshot: Any, now: datetime) -> dict:  # noqa: ARG001
        return original(snapshot, SEEDED_AT)

    endpoints._watchlist_freshness = freshness  # noqa: SLF001


def build_app():
    """Import the widget backend and swap in the synthetic stores."""
    require_test_switch()
    # pylint: disable=import-outside-toplevel
    from openbb_portfolio_intel.widget_backend import (
        account_scope,
        fund_holdings,
        ops_health,
        widgets_endpoints,
    )
    from openbb_portfolio_intel.widget_backend.main import app as backend_app

    # pylint: disable=protected-access
    fund_holdings._query = make_nport_query()  # noqa: SLF001
    fund_holdings._etf_cache_rows = synthetic_fund_rows  # noqa: SLF001
    fund_holdings._nport_rows = lambda symbol: []  # noqa: SLF001
    fund_holdings._fund_map_has = lambda symbol: False  # noqa: SLF001
    fund_holdings.scope_params = SyntheticScope(account_scope)
    _pin_watchlist_clock(widgets_endpoints)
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
