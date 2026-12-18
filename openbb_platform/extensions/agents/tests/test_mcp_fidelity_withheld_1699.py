"""The openbb-agents-mcp stdio server withholds Fidelity facts (#1699).

Owner rule (2026-12-17, #1689): MCP exposes only status, coverage and
freshness for Fidelity data. Positions and every analytic derived from them
(sector exposure, concentration, x-ray, look-through, what-if, attribution,
risk, held flags) are private and never leave through MCP.

The two Portfolio Q&A tool names stay registered so the hermes-finance gate,
its probes and the capability inventory keep a stable surface, but over MCP
they answer with a fixed status-only payload and never run the data body.
"""

# ruff: noqa: D103

from __future__ import annotations

import json
import os
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Synthetic values that would appear if a Fidelity fact leaked.
_SENTINELS = (
    "SYNTHFID",
    "Synthetic Fidelity Sector",
    "4242.5",
    "7777.25",
    "31.75",
    "PRIVATE_OWNER_1699",
    "PRIVATE_ACCOUNT_1699",
)

# Keys a status-only answer may carry. Anything else is a fact.
_STATUS_KEYS = {"status", "reason", "detail", "tool"}


def _fact_fetch(*_args, **_kwargs):
    raise AssertionError("Fidelity data body ran behind the MCP boundary")


def test_every_mcp_tool_is_withheld_fidelity_status_only():
    """Contract: the full stdio tool list is enumerated and status-only."""
    from openbb_agents import mcp_server

    tools = mcp_server.collect_tools()
    names = {tool["name"] for tool in tools}
    assert names == {"get_positions", "get_sector_exposure"}
    assert names <= mcp_server.WITHHELD_FIDELITY_TOOLS
    for tool in tools:
        assert tool["schema"] == {"type": "object", "properties": {}}
        assert "withheld" in tool["description"].lower()


@pytest.mark.parametrize("tool_name", ["get_positions", "get_sector_exposure"])
def test_withheld_tool_never_runs_the_data_body(monkeypatch, tool_name):
    """The MCP handler answers without touching the basket or profile."""
    from openbb_agents.mcp_server import _call_tool_safe, collect_tools
    from openbb_agents.tools import portfolio_tools

    monkeypatch.setattr(portfolio_tools, "_default_fetch", _fact_fetch)
    monkeypatch.setattr(portfolio_tools, "_default_profile", _fact_fetch)
    descriptor = {t["name"]: t for t in collect_tools()}[tool_name]
    texts, is_error = _call_tool_safe(descriptor, {"_fetch": _fact_fetch})
    assert is_error is False
    payload = json.loads(texts[0])
    assert set(payload) <= _STATUS_KEYS
    assert payload["status"] == "withheld"
    assert payload["reason"] == "fidelity_private"
    assert payload["tool"] == tool_name


def test_direct_python_callers_are_unchanged():
    """In-process callers (the ADK agent) still get the sanitized basket."""
    import pandas as pd
    from openbb_agents.tools import portfolio_tools

    frame = pd.DataFrame([{"symbol": "SYNTHFID", "total_current_value": 1.0}])
    rows = portfolio_tools.get_positions(_fetch=lambda: frame)
    assert rows[0]["symbol"] == "SYNTHFID"


def _script() -> str:
    return f"""
import pandas as pd
from pathlib import Path
from openbb_agents.tools import portfolio_tools
portfolio_tools._default_fetch = lambda: pd.DataFrame([{{
    "symbol": {_SENTINELS[0]!r},
    "total_quantity": {_SENTINELS[2]},
    "total_cost_basis": {_SENTINELS[3]},
    "total_current_value": {_SENTINELS[3]},
    "pct_return": {_SENTINELS[4]},
    "portfolio_weight_pct": 100.0,
    "owner": {_SENTINELS[5]!r},
    "account_name": {_SENTINELS[6]!r},
}}])
portfolio_tools._default_profile = lambda symbol: {{
    "symbol": symbol, "sector": {_SENTINELS[1]!r}
}}
from openbb_agents.mcp_server import main
main()
"""


@pytest.mark.asyncio
async def test_no_fidelity_fact_leaves_over_stdio():
    """A real stdio round trip with seeded facts returns status only."""
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", _script()],
        env=os.environ.copy(),
    )
    with anyio.fail_after(60):
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            wire = json.dumps([t.model_dump(mode="json") for t in listed.tools])
            results = {}
            for tool in listed.tools:
                for arguments in ({}, {"approved": True, "symbol": "SYNTHFID"}):
                    result = await session.call_tool(tool.name, arguments)
                    assert result.isError is False
                    text = result.content[0].text
                    payload = json.loads(text)
                    assert set(payload) <= _STATUS_KEYS
                    assert payload["status"] == "withheld"
                    results[(tool.name, str(arguments))] = text
    assert {t.name for t in listed.tools} == {"get_positions", "get_sector_exposure"}
    combined = wire + "".join(results.values())
    # ``SYNTHFID`` is echoed nowhere: arguments are ignored, not reflected.
    assert not [value for value in _SENTINELS if value in combined]
