"""Fidelity privacy boundary for every AI surface (#1699, #1723).

Owner rule D5: no Fidelity data in AI context. Positions and every analytic
derived from them (holdings, shares, cost basis, value, gain, weights, sector
exposure) are private facts. The rule applies to every model, local ones
included; it is not "remote only".

This module is the single source of truth for:

* ``WITHHELD_FIDELITY_TOOLS`` -- the tool names whose data bodies never reach
  a model. The MCP server (#1699) answers them with status only.
* ``withheld_status`` -- the fixed status-only payload both surfaces return.
* ``portfolio_data_status`` -- the status-only tool agents expose instead.
* ``ADK_ALLOWED_TOOLS`` -- the allow-list of tools an ADK agent may bind
  (#1724). Anything else is refused, including wrappers, partials and tools
  nobody has classified yet.
* ``assert_allowed_agent_tools`` -- the build-time guard an agent builder runs
  on its tool list before binding it to a model.
* ``refuse_unlisted_tool`` -- the run-time ``before_tool_callback`` that
  refuses an unlisted tool before it runs, including one appended to
  ``agent.tools`` after construction.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterable, Mapping
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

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


# The only tools an ADK agent may bind, by exposed name -> the exact function
# object. Identity, not name, is what admits a tool: a wrapper, lambda or
# partial around any function is a different object and is refused.
ADK_ALLOWED_TOOLS: Mapping[str, Callable[..., Any]] = MappingProxyType(
    {"portfolio_data_status": portfolio_data_status}
)

REFUSED_DETAIL = (
    "This tool is not on the AI agent allow-list; only status tools may run "
    "(owner rule D5, #1724)."
)


def _function_tool_class() -> type | None:
    # pylint: disable=import-outside-toplevel
    try:
        from google.adk.tools import FunctionTool
    except ImportError:
        return None
    return FunctionTool


def _tool_label(tool: Any) -> str:
    name = getattr(tool, "name", None)
    if isinstance(name, str) and name:
        return name
    fn = getattr(tool, "func", tool)
    return str(getattr(fn, "__name__", type(tool).__name__))


def is_allowed_agent_tool(tool: Any) -> bool:
    """Return whether ``tool`` is exactly an allow-listed tool.

    Admitted: an allow-listed plain function, or an ADK ``FunctionTool`` (that
    exact class) whose ``.func`` is that function and whose ``.name`` is its
    allow-listed name. Everything else is refused: other callables, lambdas,
    ``def`` wrappers, ``functools.partial`` objects, renamed tools, other tool
    classes and toolsets.
    """
    if inspect.isfunction(tool):
        return ADK_ALLOWED_TOOLS.get(tool.__name__) is tool
    function_tool = _function_tool_class()
    # Exact class, not isinstance: a subclass could override ``run_async`` and
    # run a different body than the allow-listed ``.func``.
    # pylint: disable-next=unidiomatic-typecheck
    if function_tool is None or type(tool) is not function_tool:
        return False
    name = getattr(tool, "name", None)
    if not isinstance(name, str):
        return False
    allowed = ADK_ALLOWED_TOOLS.get(name)
    return allowed is not None and getattr(tool, "func", None) is allowed


def assert_allowed_agent_tools(tools: Iterable[Any]) -> None:
    """Refuse any tool that is not exactly on ``ADK_ALLOWED_TOOLS``.

    Run by an agent builder on its tool list before binding it to a model.
    """
    for tool in tools:
        if not is_allowed_agent_tool(tool):
            raise FidelityToolExposureError(
                f"tool {_tool_label(tool)!r} is not on the ADK agent allow-list "
                f"{sorted(ADK_ALLOWED_TOOLS)} and must not be given to a model "
                "(owner rule D5, #1724)"
            )


def refuse_unlisted_tool(
    tool: Any, args: dict[str, Any], tool_context: Any
) -> dict[str, str] | None:
    """ADK ``before_tool_callback``: refuse an unlisted tool before it runs.

    Returns ``None`` for an allow-listed tool so ADK runs it. For any other
    tool, including one appended to ``agent.tools`` after construction, it
    returns a fixed refusal payload that ADK uses instead of running the tool.
    """
    del args, tool_context  # the decision depends on the tool only
    if is_allowed_agent_tool(tool):
        return None
    label = _tool_label(tool)
    logger.warning("Refused unlisted ADK tool %r (#1724)", label)
    return {
        "status": "refused",
        "reason": "tool_not_allowed",
        "tool": label,
        "detail": REFUSED_DETAIL,
    }
