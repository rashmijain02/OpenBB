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


#: Fake parent shell: personal home, live DB, provider keys and data roots.
_FAKE_PARENT = {
    "HOME": "/fake/parent-home",
    "USERPROFILE": "C:/fake/parent-profile",
    "HOMEDRIVE": "Q:",
    "HOMEPATH": "/fake/parent-homepath",
    "APPDATA": "C:/fake/parent-appdata",
    "LOCALAPPDATA": "C:/fake/parent-localappdata",
    "XDG_STATE_HOME": "/fake/parent-xdg-state",
    "XDG_CONFIG_HOME": "/fake/parent-xdg-config",
    "DB_HOST": "fake-parent-db-host",
    "DB_PORT": "13306",
    "DB_USER": "fake-parent-db-user",
    "DB_PASSWORD": "fake-parent-db-secret",
    "DB_NAME": "fake_parent_db",
    "MYSQL_HOST": "fake-parent-mysql-host",
    "MYSQL_PORT": "13307",
    "MYSQL_USER": "fake-parent-mysql-user",
    "MYSQL_PASSWORD": "fake-parent-mysql-secret",
    "MYSQL_DATABASE": "fake_parent_mysql_db",
    "FMP_API_KEY": "fake-parent-fmp-key",
    "OPENBB_FMP_API_KEY": "fake-parent-openbb-fmp-key",
    "ANTHROPIC_API_KEY": "fake-parent-anthropic-key",
    "PI_PAPER_DB": "/fake/parent-paper.db",
    "PI_PAPER_ENGINE": "mysql",
    "PI_INTRADAY_JOURNAL_ROOT": "/fake/parent-journals",
    "PI_T5_EXECUTION_AUDIT_DB": "/fake/parent-audit.db",
    "PI_T5_EXECUTE_OUTPUT_DIR": "/fake/parent-order-batches",
    "PI_PRINCIPAL_ACCOUNTS": "fake-parent-account",
    "PI_PRINCIPAL_ACCOUNTS_FILE": "/fake/parent-principals.txt",
    "PI_PORTFOLIO_API_URL": "http://fake-parent-portfolio-api",
    "PORTFOLIO_API_TOKEN": "fake-parent-portfolio-token",
    "PORTFOLIO_API_TOKEN_FILE": "/fake/parent-portfolio-token",
    "PI_POSITIONS_SOURCE": "in-process",
    "PI_OPS_DB_USER": "fake-parent-ops-user",
    "PI_OPS_DB_PASSWORD_FILE": "/fake/parent-ops-password",
    "PI_OPS_JOBS_DB": "/fake/parent-jobs.db",
    "PI_OPS_MCP_TARGETS": "x=http://fake-parent-mcp",
    "SYSTEMROOT": "C:/fake/windows",
    "PATH": "/fake/bin",
}


def _data_path_env(tmp_path: Path) -> dict[str, str]:
    return build_child_env(
        dict(_FAKE_PARENT), test_switch=True, token="t" * 16, store_dir=tmp_path
    )


def test_data_path_child_env_carries_no_parent_home_or_secret(tmp_path: Path) -> None:
    """The token-bearing child inherits no parent home, key or data root."""
    env = _data_path_env(tmp_path)
    leaked = {
        key
        for key, value in env.items()
        if "fake-parent" in value or "fake/parent" in value or "fake_parent" in value
    }
    assert not leaked
    for key in ("FMP_API_KEY", "OPENBB_FMP_API_KEY", "ANTHROPIC_API_KEY"):
        assert key not in env
    for key in (
        "PI_PRINCIPAL_ACCOUNTS",
        "PI_PRINCIPAL_ACCOUNTS_FILE",
        "PI_PORTFOLIO_API_URL",
        "PORTFOLIO_API_TOKEN",
        "PORTFOLIO_API_TOKEN_FILE",
        "PI_POSITIONS_SOURCE",
        "PI_OPS_DB_USER",
        "PI_OPS_DB_PASSWORD_FILE",
        "PI_OPS_MCP_TARGETS",
    ):
        assert key not in env
    # OS plumbing the interpreter needs is kept.
    assert env["SYSTEMROOT"] == "C:/fake/windows"
    assert env["PATH"] == "/fake/bin"


def test_data_path_child_home_and_data_roots_are_scratch(tmp_path: Path) -> None:
    """Home and every root the token unlocks live in the run's scratch dir."""
    env = _data_path_env(tmp_path)
    scratch = tmp_path.resolve()
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "PI_PAPER_DB",
        "PI_INTRADAY_JOURNAL_ROOT",
        "PI_T5_EXECUTION_AUDIT_DB",
        "PI_T5_EXECUTE_OUTPUT_DIR",
        "PI_OPS_JOBS_DB",
    ):
        assert Path(env[key]).resolve().is_relative_to(scratch), key
    assert env["PI_PAPER_ENGINE"] == "sqlite"
    assert not Path(env["PI_PAPER_DB"]).exists()
    assert "HOMEDRIVE" not in env and "HOMEPATH" not in env


def test_data_path_child_databases_point_at_a_dead_host(tmp_path: Path) -> None:
    """DB_* and MYSQL_* point at a closed loopback port."""
    env = _data_path_env(tmp_path)
    for prefix in ("DB", "MYSQL"):
        assert env[f"{prefix}_HOST"] == "127.0.0.1"
        assert env[f"{prefix}_PORT"] == "1"
        assert env[f"{prefix}_USER"] == "nobody"
        assert env[f"{prefix}_PASSWORD"] == "x"  # noqa: S105
    assert env["DB_NAME"] == "nonexistent"
    assert env["MYSQL_DATABASE"] == "nonexistent"


def test_data_path_child_needs_a_scratch_dir() -> None:
    """The switch without a scratch dir is refused (no fallback to parent)."""
    with pytest.raises(HarnessSetupError, match="scratch"):
        build_child_env(dict(_FAKE_PARENT), test_switch=True, token="t" * 16)


def test_seeded_backend_unknown_attribute_is_attribute_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only ``app`` is gated; other names raise AttributeError (hasattr-safe)."""
    monkeypatch.delenv(_SWITCH, raising=False)
    assert not hasattr(seeded_backend, "no_such_attribute")
    with pytest.raises(AttributeError):
        getattr(seeded_backend, "no_such_attribute")  # noqa: B009
    with pytest.raises(seeded_backend.TestSwitchError):
        getattr(seeded_backend, "app")  # noqa: B009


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
