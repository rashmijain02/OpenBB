"""Real stdio validation: Agents portfolio tools are status only (#1699)."""

import json
import os
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def _script(mode: str = "data") -> str:
    return f"""
import pandas as pd
from openbb_agents.tools import portfolio_tools
mode = {mode!r}
if mode == "data":
    portfolio_tools._default_fetch = lambda: pd.DataFrame([{{
        "symbol": "SYNTH",
        "total_quantity": 2,
        "total_cost_basis": 10.0,
        "total_current_value": 12.0,
        "pct_return": 20.0,
        "portfolio_weight_pct": 100.0,
        "owner": "PRIVATE_OWNER",
        "account_name": "PRIVATE_ACCOUNT",
        "avg_cost_basis": 5.0,
    }}])
    portfolio_tools._default_profile = lambda symbol: {{
        "symbol": symbol, "sector": "Synthetic Sector"
    }}
elif mode == "empty":
    portfolio_tools._default_fetch = lambda: pd.DataFrame()
elif mode == "basket_error":
    def fail_fetch():
        raise RuntimeError("C:/private/basket.db password=SECRET")
    portfolio_tools._default_fetch = fail_fetch
elif mode == "profile_error":
    portfolio_tools._default_fetch = lambda: pd.DataFrame([{{
        "symbol": "SYNTH", "total_current_value": 12.0
    }}])
    def fail_profile(symbol):
        raise RuntimeError(
            "C:/private/profile.db credential=SECRET " + symbol
        )
    portfolio_tools._default_profile = fail_profile
from openbb_agents.mcp_server import main
main()
"""


async def _call(mode: str, tool: str):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", _script(mode)],
        env=os.environ.copy(),
    )
    with anyio.fail_after(30):
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as session,
        ):
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "openbb-agents"
            listed = await session.list_tools()
            assert {item.name for item in listed.tools} == {
                "get_positions",
                "get_sector_exposure",
            }
            return await session.call_tool(tool, {})


_LEAKS = (
    "SYNTH",
    "Synthetic Sector",
    "PRIVATE_OWNER",
    "PRIVATE_ACCOUNT",
    "account_name",
    "owner",
    "avg_cost_basis",
    "SECRET",
    "private/",
)


def _assert_withheld(result, tool: str) -> None:
    assert result.isError is False
    text = result.content[0].text
    payload = json.loads(text)
    assert payload["status"] == "withheld"
    assert payload["reason"] == "fidelity_private"
    assert payload["tool"] == tool
    assert not [value for value in _LEAKS if value in text]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["data", "empty", "basket_error", "profile_error"])
@pytest.mark.parametrize("tool", ["get_positions", "get_sector_exposure"])
async def test_fidelity_tools_are_status_only_over_stdio(mode: str, tool: str):
    """Whatever the basket holds or raises, MCP returns status only (#1699)."""
    _assert_withheld(await _call(mode, tool), tool)
