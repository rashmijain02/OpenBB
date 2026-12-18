"""Data-path coverage via a test-only token and synthetic seeded stores (#1721)."""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

import httpx
import pytest
from openbb_browser_test_harness import seeded_backend
from openbb_browser_test_harness.drivers import standalone_driver as sd
from openbb_browser_test_harness.drivers.standalone_driver import (
    HarnessSetupError,
    StandaloneDriver,
    build_child_env,
    checkout_pythonpath,
)

_SWITCH = seeded_backend.TEST_SWITCH_ENV


def test_token_and_stores_refused_without_test_switch(tmp_path: Path) -> None:
    with pytest.raises(HarnessSetupError, match="test switch"):
        build_child_env({}, test_switch=False, token="x" * 16)
    with pytest.raises(HarnessSetupError, match="test switch"):
        build_child_env({}, test_switch=False, store_dir=tmp_path)


def test_child_env_without_switch_has_no_token_or_demo_account() -> None:
    parent = {"PI_WIDGET_BACKEND_TOKEN": "leak", "PI_ALLOW_DEMO_ACCOUNT": "1"}
    env = build_child_env(parent, test_switch=False)
    assert "PI_WIDGET_BACKEND_TOKEN" not in env
    assert "PI_ALLOW_DEMO_ACCOUNT" not in env
    assert _SWITCH not in env
    assert parent == {"PI_WIDGET_BACKEND_TOKEN": "leak", "PI_ALLOW_DEMO_ACCOUNT": "1"}


def test_child_env_with_switch_is_child_only(tmp_path: Path) -> None:
    before = dict(os.environ)
    env = build_child_env(
        dict(os.environ), test_switch=True, token="t" * 16, store_dir=tmp_path
    )
    assert env["PI_WIDGET_BACKEND_TOKEN"] == "t" * 16
    assert env["PI_ALLOW_DEMO_ACCOUNT"] == "1"
    assert env[_SWITCH] == "1"
    assert Path(env["OPENBB_BACKTEST_RUN_STORE"]).is_file()
    assert dict(os.environ) == before  # never leaks into the parent


@pytest.mark.parametrize(
    "name", ["PI_ALLOW_DEMO_ACCOUNT", "PI_WIDGET_BACKEND_TOKEN", _SWITCH]
)
def test_parent_shell_with_test_switches_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    for key in ("PI_WIDGET_BACKEND_AUTH_MODE", "PI_WIDGET_BACKEND_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(name, "1")
    ok, reason = sd._parent_auth_env_ok()
    assert not ok
    assert name in reason


def test_seeded_app_cannot_load_without_test_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_SWITCH, raising=False)
    with pytest.raises(seeded_backend.TestSwitchError):
        seeded_backend.build_app()
    with pytest.raises(seeded_backend.TestSwitchError):
        getattr(seeded_backend, "app")  # noqa: B009 - what uvicorn does


def test_demo_account_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PI_ALLOW_DEMO_ACCOUNT", raising=False)
    from openbb_portfolio_intel.widget_backend.provenance import (
        demo_account_allowed,
    )

    assert demo_account_allowed() is False


def test_checkout_pythonpath_prefers_this_checkout() -> None:
    path = checkout_pythonpath("elsewhere").split(os.pathsep)
    assert path[-1] == "elsewhere"
    assert any(p.endswith(os.path.join("extensions", "portfolio_intel")) for p in path)
    assert all(Path(p).is_dir() for p in path[:-1])


def test_seeded_backtest_store_is_synthetic_and_readable(tmp_path: Path) -> None:
    env = seeded_backend.seed_stores(tmp_path)
    conn = sqlite3.connect(env["OPENBB_BACKTEST_RUN_STORE"])
    try:
        strategies = {r[0] for r in conn.execute("SELECT strategy FROM bt_runs")}
        equity = [float(r[0]) for r in conn.execute("SELECT equity FROM bt_equity")]
        runs = conn.execute("SELECT COUNT(*) FROM bt_runs").fetchone()[0]
        validations = conn.execute("SELECT COUNT(*) FROM bt_validations").fetchone()[0]
    finally:
        conn.close()
    assert runs == 2 and validations == 2
    assert all(s.startswith("synthetic_") for s in strategies)
    assert all(v % 1000 == 0 for v in equity)  # round numbers only


def test_seeded_nport_tables_are_synthetic() -> None:
    query = seeded_backend.make_nport_query()
    funds = query("SELECT fund_name, ticker FROM sec_nport_fund_map")
    assert funds and all(f["fund_name"].startswith("Synthetic Fund") for f in funds)
    pcts = [h["pct_nav"] for h in query("SELECT pct_nav FROM sec_nport_holdings")]
    assert all(float(p) * 2 == int(float(p) * 2) for p in pcts)  # halves only
    assert not re.search(r"\d{9}", str(funds))  # no account-like identifiers


_LIVE = os.environ.get("BROWSER_HARNESS_LIVE") == "1"


@pytest.mark.skipif(not _LIVE, reason="spawns uvicorn; set BROWSER_HARNESS_LIVE=1")
@pytest.mark.asyncio
async def test_data_path_returns_seeded_data_and_token_is_enforced() -> None:
    driver = StandaloneDriver(step_timeout_s=30.0)
    await driver.setup()
    try:
        assert driver.client is not None
        authed = await driver.client.get("/pi/nport", params={"symbol": "AAPL"})
        assert authed.status_code == 200
        funds = [r["fund"] for r in authed.json()]
        assert funds and all(f.startswith("Synthetic Fund") for f in funds)
        runs = await driver.client.get("/pi/backtest/lab/runs")
        assert runs.json()[0]["strategy"].startswith("synthetic_")
        # The throwaway token is real: no bearer, no data.
        async with httpx.AsyncClient(base_url=driver.base_url) as bare:
            denied = await bare.get("/pi/nport", params={"symbol": "AAPL"})
        assert denied.status_code == 403
    finally:
        await driver.teardown()


@pytest.mark.skipif(not _LIVE, reason="spawns uvicorn; set BROWSER_HARNESS_LIVE=1")
@pytest.mark.asyncio
async def test_without_data_path_child_has_no_token() -> None:
    driver = StandaloneDriver(data_path=False)
    await driver.setup()
    try:
        assert driver.client is not None
        resp = await driver.client.get("/pi/nport", params={"symbol": "AAPL"})
        assert resp.json()[0]["note"].startswith("blocked")
    finally:
        await driver.teardown()
