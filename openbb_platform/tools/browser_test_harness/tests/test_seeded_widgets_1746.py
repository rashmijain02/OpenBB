"""Seeded intraday journal, ETF overlap and watchlist stores (#1746).

Synthetic only: every store is written to a temp dir and the backend runs
in-process with a synthetic token. Nothing reaches MySQL, FMP or a broker.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
from openbb_browser_test_harness import seeded_backend
from openbb_browser_test_harness.drivers.standalone_driver import (
    _CHECKOUT_PACKAGES,
    StandaloneDriver,
    build_child_env,
)

_SYNTHETIC_SYMBOL = re.compile(r"^SYN[0-9A-Z]$")


def test_child_env_points_new_stores_at_scratch(tmp_path: Path) -> None:
    env = build_child_env({}, test_switch=True, token="t" * 16, store_dir=tmp_path)
    scratch = tmp_path.resolve()
    for key in (
        "PI_INTRADAY_JOURNAL_ROOT",
        "OPENBB_FMP_TRADING_STATE_DIR",
        "PI_SNAPSHOT_DB",
    ):
        assert Path(env[key]).resolve().is_relative_to(scratch), key
    assert Path(env["PI_SNAPSHOT_DB"]).is_file()
    assert list(Path(env["PI_INTRADAY_JOURNAL_ROOT"]).glob("s*.ndjson"))
    assert (Path(env["OPENBB_FMP_TRADING_STATE_DIR"]) / "alerts.json").is_file()


def test_child_loads_the_checkout_fmp_trading() -> None:
    assert "fmp_trading" in _CHECKOUT_PACKAGES


def test_journal_and_alerts_are_synthetic(tmp_path: Path) -> None:
    seeded_backend.seed_stores(tmp_path)
    text = (tmp_path / "journals").glob("s*.ndjson").__next__().read_text("utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    symbols = {e["payload"]["symbol"] for e in events if "symbol" in e["payload"]}
    assert symbols and all(_SYNTHETIC_SYMBOL.match(s) for s in symbols)
    prices = [
        float(e["payload"]["fill_price"]) for e in events if e["event_type"] == "fill"
    ]
    assert prices and all(p == int(p) for p in prices)  # round numbers only
    alerts = json.loads((tmp_path / "fmp_trading" / "alerts.json").read_text("utf-8"))
    assert all(_SYNTHETIC_SYMBOL.match(a["spec"]["symbol"]) for a in alerts)


def test_etf_overlap_inputs_are_synthetic() -> None:
    rows = seeded_backend.synthetic_position_rows()
    assert {r["owner"] for r in rows} == {seeded_backend.SYNTHETIC_OWNER}
    assert all(r["current_value"] % 10000 == 0 for r in rows)
    assert all(r["description"].startswith("Synthetic") for r in rows)
    for fund in ("SYNA", "SYNB"):
        held = seeded_backend.synthetic_fund_rows(fund)
        assert held and sum(h["weight"] for h in held) == 100.0
        assert all(_SYNTHETIC_SYMBOL.match(h["symbol"]) for h in held)
    assert seeded_backend.synthetic_fund_rows("AAPL") == []


_LIVE = os.environ.get("BROWSER_HARNESS_LIVE") == "1"
_live = pytest.mark.skipif(not _LIVE, reason="spawns uvicorn; BROWSER_HARNESS_LIVE=1")


async def _get(path: str, **params: str):
    driver = StandaloneDriver(step_timeout_s=30.0)
    await driver.setup()
    try:
        assert driver.client is not None
        return (await driver.client.get(path, params=params)).json()
    finally:
        await driver.teardown()


@_live
@pytest.mark.asyncio
async def test_seeded_intraday_positions() -> None:
    positions = await _get("/tt/intraday/positions")
    assert [(p["symbol"], p["side"], p["qty"]) for p in positions] == [
        ("SYN1", "LONG", 100)
    ]


@_live
@pytest.mark.asyncio
async def test_seeded_intraday_cooldown_is_the_stopped_symbol() -> None:
    cooldowns = await _get("/tt/intraday/cooldowns")
    assert cooldowns[0]["scope"] == "SYN2"
    assert cooldowns[0]["state"] == "expired"


@_live
@pytest.mark.asyncio
async def test_seeded_etf_overlap() -> None:
    rows = await _get("/pi/etf_overlap", owner=seeded_backend.SYNTHETIC_OWNER)
    assert len(rows) == 1
    assert rows[0]["pair"] == "SYNA / SYNB"
    assert rows[0]["overlap_pct"] == 50.0 and rows[0]["state"] == "known"


@_live
@pytest.mark.asyncio
async def test_seeded_watchlist_is_fresh_at_the_pinned_clock() -> None:
    rows = await _get("/tt/watchlist/signals")
    assert [r["symbol"] for r in rows] == ["SYN1", "SYN2"]
    assert {r["state"] for r in rows} == {"fresh"}
