"""portfolio_qa — Portfolio Q&A agent (ADK LlmAgent) with no Fidelity data.

Owner rule D5 ("no Fidelity data in AI context", #1723): this agent is never
given a tool that returns Fidelity positions or analytics derived from them
(holdings, shares, cost basis, value, gain, weights, sector exposure). That
holds for every model, local ``ollama/*`` models included. Its only tool is
``portfolio_data_status``, which reports that the data is withheld, reusing
the status-only payload the MCP server returns for the same tools (#1699).

Tools are admitted by an allow-list (#1724), not a deny-list:
``build_portfolio_qa_agent`` runs ``assert_allowed_agent_tools`` on its tool
list before binding it to a model, so wiring any other tool in fails at
construction time. The agent's ``before_tool_callback`` checks the same
allow-list at run time, so a tool appended to ``agent.tools`` later is refused
before it runs.

Usage::

    from openbb_agents.agents.portfolio_qa import build_portfolio_qa_agent

    agent = build_portfolio_qa_agent(model="openai/gpt-4o")
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.tools import FunctionTool

from openbb_agents.fidelity_privacy import (
    assert_allowed_agent_tools,
    portfolio_data_status,
    refuse_unlisted_tool,
)

_SYSTEM_INSTRUCTION = """\
You are a read-only portfolio assistant. You cannot see the user's positions,
holdings, share counts, cost basis, market value, gains, weights or sector
exposure: Fidelity portfolio data is private and is never shared with you.

Rules you MUST follow:
- You never make investment recommendations (no buy/sell/hold).
- You never fabricate numbers. Never guess or invent positions or portfolio
  figures.
- If asked about the user's portfolio, call ``portfolio_data_status`` and
  explain that the data is withheld for privacy; point the user to the
  portfolio app, which shows it locally.
- If a question cannot be answered with your available tools, explain what is
  missing rather than guessing.
"""


def portfolio_qa_tools() -> list[Callable[..., Any]]:
    """Return the callables this agent may expose to a model."""
    tools: list[Callable[..., Any]] = [portfolio_data_status]
    assert_allowed_agent_tools(tools)
    return tools


def build_portfolio_qa_agent(
    *,
    model: str = "openai/gpt-4o",
) -> LlmAgent:
    """Build and return the portfolio_qa LlmAgent.

    Parameters
    ----------
    model:
        LiteLLM model identifier. At runtime this should come from
        ``config.get_analytical_model()``; a default is provided for tests.
        The tool set is the same for every model, local or remote.

    Returns
    -------
    LlmAgent
        Configured with the status-only tool and the run-time allow-list
        callback; no Fidelity data tools.
    """
    tools = [FunctionTool(func=fn) for fn in portfolio_qa_tools()]
    assert_allowed_agent_tools(tools)

    return LlmAgent(
        name="portfolio_qa",
        model=model,
        instruction=_SYSTEM_INSTRUCTION,
        tools=tools,
        before_tool_callback=refuse_unlisted_tool,
        description=(
            "Read-only portfolio assistant. Cannot see Fidelity positions or "
            "derived analytics; reports their status only."
        ),
    )
