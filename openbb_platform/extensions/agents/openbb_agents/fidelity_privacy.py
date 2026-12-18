"""Fidelity privacy boundary for every AI surface (#1699, #1723).

Owner rule D5: no Fidelity data in AI context. Positions and every analytic
derived from them (holdings, shares, cost basis, value, gain, weights, sector
exposure) are private facts. The rule applies to every model, local ones
included; it is not "remote only".

This module is the single source of truth for:

* ``WITHHELD_FIDELITY_TOOLS`` -- the tool names whose data bodies never reach
  a model. The MCP server (#1699) answers them with status only, and no ADK
  agent may be given them (#1723).
* ``withheld_status`` -- the fixed status-only payload both surfaces return.
* ``portfolio_data_status`` -- the status-only tool agents expose instead.
* ``assert_no_fidelity_tools`` -- the guard an agent builder runs on its tool
  list before binding it to a model.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

WITHHELD_FIDELITY_TOOLS: frozenset[str] = frozenset(
    {"get_positions", "get_sector_exposure"}
)

WITHHELD_DETAIL = (
    "Fidelity positions and analytics derived from them are private; "
    "AI surfaces report status, coverage and freshness only."
)


class FidelityToolExposureError(RuntimeError):
    """Raised when a Fidelity-derived tool would be bound to a model."""


def withheld_status(tool_name: str) -> dict[str, str]:
    """Return the fixed status-only payload for a withheld Fidelity tool."""
    return {
        "status": "withheld",
        "reason": "fidelity_private",
        "tool": tool_name,
        "detail": WITHHELD_DETAIL,
    }


def portfolio_data_status() -> dict[str, Any]:
    """Report that Fidelity portfolio data is withheld from this assistant.

    Returns status only: no symbols, shares, values, weights or sectors.
    """
    return {
        "status": "withheld",
        "reason": "fidelity_private",
        "withheld_tools": sorted(WITHHELD_FIDELITY_TOOLS),
        "detail": WITHHELD_DETAIL,
    }


def _withheld_functions() -> set[Any]:
    # pylint: disable=import-outside-toplevel
    from openbb_agents.tools import portfolio_tools

    return {
        fn
        for fn in (getattr(portfolio_tools, n, None) for n in WITHHELD_FIDELITY_TOOLS)
        if fn is not None
    }


def assert_no_fidelity_tools(tools: Iterable[Any]) -> None:
    """Refuse any tool that is, or is named like, a withheld Fidelity tool.

    Accepts plain callables and ADK ``FunctionTool`` objects (``.func`` /
    ``.name``). A tool is refused when its callable is a real withheld
    function or its exposed name is in ``WITHHELD_FIDELITY_TOOLS``.
    """
    real = _withheld_functions()
    for tool in tools:
        fn = getattr(tool, "func", tool)
        name = getattr(tool, "name", None) or getattr(fn, "__name__", "")
        if fn in real or name in WITHHELD_FIDELITY_TOOLS:
            raise FidelityToolExposureError(
                f"tool {name!r} returns Fidelity data and must not be given "
                "to a model (owner rule D5, #1723)"
            )
