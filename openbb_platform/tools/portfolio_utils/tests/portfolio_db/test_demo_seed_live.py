r"""Opt-in live test: the synthetic demo seed on a THROWAWAY MySQL 8.4 (#1686).

Seeds the demo schemas through :mod:`portfolio_utils.portfolio_db.demo_seed`,
then checks that the canonical read API returns non-empty positions, balances
and activities (with the correction and the cancellation), that the erased
owner reads as a miss, that the mirror status surface (coverage and sync
status, the status-only data MCP may expose) reports coverage and a fresh last
success, and that a re-run writes nothing. Gated and guarded like
``test_ddl_live_smoke.py`` (``PDP_DDL_SMOKE_DSN``, loopback only, never port
3306)::

    docker run -d --rm --name pdp-demo -p 127.0.0.1:34086:3306 \\
        -e MYSQL_ROOT_PASSWORD=<random> mysql:8.4
    PDP_DDL_SMOKE_DSN='mysql://root:<random>@127.0.0.1:34086' pytest -m integration \\
        tests/portfolio_db/test_demo_seed_live.py

Both demo schemas are dropped afterwards. All data is synthetic; no SnapTrade
call is made.
"""

# pylint: disable=redefined-outer-name,unused-import
# ruff: noqa: D103, F401, F811, S608

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from portfolio_utils.portfolio_db import (
    demo_seed as ds,
    freshness,
)
from portfolio_utils.portfolio_db.erasure_ledger import LEDGER_ENV
from portfolio_utils.portfolio_db.read_api.repository import PortfolioReadRepository
from portfolio_utils.portfolio_db.read_api.service import ReadService
from portfolio_utils.snaptrade_cache.read_api.repository import MirrorReadRepository
from portfolio_utils.snaptrade_cache.read_api.service import (
    MirrorReadService,
    MirrorScope,
)

from .test_ddl_live_smoke import Smoke, _connect, _offline, smoke

pytestmark = pytest.mark.integration

DB, MIRROR = ds.DEFAULT_DATABASE, ds.DEFAULT_MIRROR_DATABASE
KEY = b"synthetic-demo-ref-key-0123456789abcdef"
OWNER_A = ds._id("owner", "a")  # pylint: disable=protected-access
OWNER_B = ds._id("owner", "b")  # pylint: disable=protected-access


def _argv(smoke: Smoke, ledger: str, *extra: str) -> list[str]:
    return [
        "--host",
        smoke.host,
        "--port",
        str(smoke.port),
        "--user",
        smoke.user,
        "--tls",
        "disabled",
        "--ledger",
        ledger,
        *extra,
    ]


@pytest.fixture
def seeded(smoke: Smoke, tmp_path, monkeypatch) -> Iterator[tuple[list[str], dict]]:
    monkeypatch.setenv(LEDGER_ENV, str(tmp_path / "unused.demo.ledger"))  # restored
    env = {ds.PASSWORD_ENV: smoke.password}
    argv = _argv(smoke, str(tmp_path / "erasure.demo.ledger"))
    lines: list[str] = []
    try:
        assert ds.main([*argv, "--reset"], out=lines.append, env=env) == 0, lines
        assert "seeded" in lines
        assert smoke.password not in "\n".join(lines)
        yield argv, env
    finally:
        admin = _connect(smoke)
        for name in (DB, MIRROR):
            admin.cursor().execute(f"DROP DATABASE IF EXISTS `{name}`")
        admin.close()


def _read(smoke: Smoke) -> ReadService:
    def connect():
        conn = _connect(smoke, DB)
        conn.autocommit(False)
        return conn

    return ReadService(PortfolioReadRepository(connect, DB))


def _accounts(svc: ReadService, owner: str) -> dict[str, str]:
    return {a["masked_label"]: a["id"] for a in svc.list_accounts(owner)["data"]}


def test_read_api_serves_positions_balances_activities(seeded, smoke):
    svc = _read(smoke)
    accts = _accounts(svc, OWNER_A)
    assert len(accts) == 2
    brokerage = next(v for k, v in accts.items() if k.endswith("0001"))
    ira = next(v for k, v in accts.items() if k.endswith("0002"))

    pos = svc.read_resource(OWNER_A, brokerage, "positions")
    assert pos["cache_state"] == "hit"
    units = {r["symbol"]: r["units"] for r in pos["data"]}
    assert set(units) == {"AAPL", "MSFT", "VTI"}
    assert units["VTI"].startswith("24.")  # the second (superseding) generation
    assert pos["meta"]["coverage"] is not None
    ira_pos = svc.read_resource(OWNER_A, ira, "positions")
    assert {r["symbol"] for r in ira_pos["data"]} == {"BND", "SPY"}

    for account in (brokerage, ira):
        bal = svc.read_resource(OWNER_A, account, "balances")
        assert bal["cache_state"] == "hit" and bal["data"]

    acts = svc.read_resource(OWNER_A, brokerage, "activities")
    assert acts["cache_state"] == "hit" and acts["data"]
    amounts = [r["amount"] for r in acts["data"]]
    assert "25.00000000" in amounts  # the correction is the effective revision
    assert "20.00000000" not in amounts
    assert "-200.00000000" not in amounts  # the cancelled AAPL buy is not counted
    assert svc.read_resource(OWNER_A, ira, "activities")["data"]


def test_erased_owner_has_no_snaptrade_facts(seeded, smoke):
    svc = _read(smoke)
    (closed,) = _accounts(svc, OWNER_B).values()
    env = svc.read_resource(OWNER_B, closed, "positions")
    assert env["cache_state"] == "miss" and env["data"] is None


def test_mirror_status_reports_coverage_and_freshness(seeded, smoke):
    conn = _connect(smoke, DB)
    binding = conn.cursor()
    binding.execute("SELECT id FROM connector_bindings WHERE owner_id=%s", (OWNER_A,))
    (binding_id,) = binding.fetchone()
    conn.close()
    svc = MirrorReadService(
        MirrorReadRepository(lambda: _connect(smoke, MIRROR), MIRROR)
    )
    scope = MirrorScope(OWNER_A, binding_id, KEY)
    cov = svc.coverage(scope)["data"]
    assert {r["resource"] for r in cov} == {"positions_all", "balances_v2"}
    assert all(r["state"] == "complete" for r in cov)
    status = svc.sync_status(scope)
    assert status["meta"]["summary"]["state_counts"] == {"complete": 1}
    last = datetime.fromisoformat(
        status["meta"]["summary"]["last_success_at"].replace("Z", "+00:00")
    )
    assert freshness.classify(last, datetime.now(timezone.utc)) == "fresh"
    text = str(status) + str(cov)
    assert "demo-remote" not in text and binding_id not in text  # status only


def test_rerun_is_idempotent(seeded, smoke):
    argv, env = seeded
    first: list[str] = []
    assert ds.main(argv, out=first.append, env=env) == 0
    assert "already seeded: nothing written" in first
    second: list[str] = []
    assert ds.main(argv, out=second.append, env=env) == 0
    assert [ln for ln in first if ln.startswith("  ")] == [
        ln for ln in second if ln.startswith("  ")
    ]
