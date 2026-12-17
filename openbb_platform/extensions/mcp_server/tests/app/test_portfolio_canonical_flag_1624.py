"""#1624: with PORTFOLIO_WIDGETS_CANONICAL on, no portfolio_* widget reaches MCP.

The static capability policy cannot follow a runtime flag, so the Portfolio
composition withholds the canonical widget routes while the flag is on. The
flag-off inventory is unchanged (covered by ``test_portfolio_adapter``).
"""

from unittest.mock import patch

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from openbb_mcp_server.adapters.portfolio import (
    APPROVED_PORTFOLIO_PATHS,
    compose_portfolio_app,
)
from openbb_mcp_server.app.app import create_mcp_server
from openbb_mcp_server.models.settings import MCPSettings
from openbb_portfolio import canonical

CANONICAL_PATHS = {
    "/portfolio/" + w.removeprefix("portfolio_") for w in canonical.WIDGET_IDS
}
CANONICAL_TOOLS = {
    f"portfolio_{p.strip('/').replace('/', '_')}" for p in CANONICAL_PATHS
}
SENTINEL = 987654.321


def _paths(app: FastAPI) -> set[str]:
    return {r.path for r in app.router.routes if isinstance(r, APIRoute)}


def test_canonical_paths_are_the_seven_portfolio_widgets():
    """Every canonical widget maps onto an approved Portfolio route."""
    assert len(CANONICAL_PATHS) == 7
    assert CANONICAL_PATHS <= APPROVED_PORTFOLIO_PATHS


def test_flag_off_composes_every_approved_route(monkeypatch):
    """Off (the default) nothing changes: all 19 approved routes are composed."""
    monkeypatch.delenv(canonical.ENABLE_ENV, raising=False)
    assert _paths(compose_portfolio_app(FastAPI())) >= APPROVED_PORTFOLIO_PATHS


def test_flag_on_withholds_canonical_routes(monkeypatch):
    """On, the composition drops the seven canonical widget routes only."""
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    composed = _paths(compose_portfolio_app(FastAPI()))
    assert CANONICAL_PATHS.isdisjoint(composed)
    assert composed >= APPROVED_PORTFOLIO_PATHS - CANONICAL_PATHS


def _synthetic_read(*_args, **_kwargs) -> canonical.Read:
    lots = pd.DataFrame(
        [
            {
                "generation_id": "SYNTH-GEN",
                "account_name": "PRIVATE",
                "symbol": "SYNTH",
                "description": "",
                "quantity": SENTINEL,
                "avg_cost_basis": SENTINEL,
                "cost_basis_total": SENTINEL,
                "current_value": SENTINEL,
                "total_gain_loss": 0.0,
                "currency": "USD",
                "term": "long",
                "acquired": None,
                "share_source": "",
                "snapshot_date": "2026-01-02",
            }
        ]
    )
    return canonical.Read(lots, {"source": "canonical", "cache_state": "hit"})


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["portfolio-read", "portfolio-ops"])
async def test_flag_on_portfolio_profiles_list_and_call_no_canonical_tool(
    monkeypatch, profile
):
    """Composed with the flag on, the tools are absent and a call is refused."""
    monkeypatch.setenv(canonical.ENABLE_ENV, "1")
    settings = MCPSettings(
        api_prefix="/api/v1",
        capability_profile=profile,
        default_tool_categories=["all"],
        default_skills_dir=None,
    )
    mcp = create_mcp_server(settings, FastAPI(), auth=("synthetic-user", "x" * 32))
    names = {tool.name for tool in await mcp.list_tools()}
    assert CANONICAL_TOOLS.isdisjoint(names)
    assert "portfolio_espp_purchases" in names  # the rest of the profile stays

    payloads = []
    with patch.object(canonical, "read", side_effect=_synthetic_read), patch.object(
        canonical,
        "history",
        return_value=([{"total_current_value": SENTINEL}], {}),
    ):
        for tool in sorted(CANONICAL_TOOLS):
            try:
                payloads.append(str(await mcp.call_tool(tool, {})))
            except Exception as exc:  # noqa: BLE001  # refused: inspect the text
                payloads.append(f"{type(exc).__name__}: {exc}")
            else:
                pytest.fail(f"{tool} answered with the canonical flag on")
    text = "\n".join(payloads)
    assert str(SENTINEL) not in text and "987654" not in text
    assert "PRIVATE" not in text and "SYNTH" not in text
