"""#1723: no Fidelity data in AI context, for every ADK agent and every model.

Owner rule D5 ("no Fidelity data in AI context") is not limited to remote
models, so the guard runs for local (``ollama/*``) models too. Offline: no
LLM, network or database is touched.
"""

from __future__ import annotations

import ast
import functools
import importlib.util
import sys
import types
from pathlib import Path

import pytest

# Deliberately NOT marked ``requires_agents``: this privacy guard must run on
# stock CI too. When ``google.adk`` is not installed, the ``_adk`` fixture
# swaps in a minimal recording stand-in for ``LlmAgent`` / ``FunctionTool``
# that keeps every constructor kwarg, so the tools handed to the agent are
# what the tests inspect either way.

_EXT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_EXT_ROOT))

_PACKAGE = _EXT_ROOT / "openbb_agents"

# Remote and local models alike: the rule is not "remote only".
MODELS = [
    "openai/gpt-4o",
    "anthropic/claude-sonnet-4",
    "gemini/gemini-2.0-flash",
    "ollama/llama3",
    "ollama_chat/qwen2.5",
]

# ADK agent classes whose construction could bind tools to a model.
_ADK_AGENT_CLASSES = {
    "LlmAgent",
    "Agent",
    "LoopAgent",
    "SequentialAgent",
    "ParallelAgent",
}


def _tool_callable(tool):
    return getattr(tool, "func", tool)


def _tool_name(tool) -> str:
    return getattr(tool, "name", None) or _tool_callable(tool).__name__


def _withheld_functions():
    from openbb_agents.fidelity_privacy import WITHHELD_FIDELITY_TOOLS
    from openbb_agents.tools import portfolio_tools

    return {getattr(portfolio_tools, name) for name in WITHHELD_FIDELITY_TOOLS}


def _adk_installed() -> bool:
    try:
        return importlib.util.find_spec("google.adk") is not None
    except ModuleNotFoundError:
        return False


class _RecordingLlmAgent:  # pylint: disable=too-few-public-methods
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _RecordingFunctionTool:  # pylint: disable=too-few-public-methods
    def __init__(self, func):
        self.func = func
        # Like ADK: a partial takes the wrapped callable's name.
        target = func.func if isinstance(func, functools.partial) else func
        self.name = getattr(target, "__name__", type(target).__name__)


@pytest.fixture(autouse=True)
def _adk(monkeypatch):
    """Real ADK when installed, else a recording stand-in; fresh agent module."""
    monkeypatch.delitem(sys.modules, "openbb_agents.agents.portfolio_qa", False)
    if _adk_installed():
        return
    google = sys.modules.get("google") or types.ModuleType("google")
    adk = types.ModuleType("google.adk")
    agents = types.ModuleType("google.adk.agents")
    tools = types.ModuleType("google.adk.tools")
    agents.LlmAgent = _RecordingLlmAgent
    tools.FunctionTool = _RecordingFunctionTool
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.adk", adk)
    monkeypatch.setitem(sys.modules, "google.adk.agents", agents)
    monkeypatch.setitem(sys.modules, "google.adk.tools", tools)


@pytest.fixture(autouse=True)
def _no_data_access(monkeypatch):
    """Any read of the basket or profile fails the test loudly."""
    from openbb_agents.tools import portfolio_tools

    def _boom(*_a, **_k):
        raise AssertionError("Fidelity data path reached from an agent tool")

    monkeypatch.setattr(portfolio_tools, "_default_fetch", _boom, raising=False)
    monkeypatch.setattr(portfolio_tools, "_default_profile", _boom, raising=False)


@pytest.mark.parametrize("model", MODELS)
def test_portfolio_qa_exposes_no_withheld_tool_for_any_model(model):
    """No withheld name or real data function is bound, for any model."""
    from openbb_agents.agents.portfolio_qa import build_portfolio_qa_agent
    from openbb_agents.fidelity_privacy import WITHHELD_FIDELITY_TOOLS

    agent = build_portfolio_qa_agent(model=model)
    names = {_tool_name(t) for t in agent.tools}
    funcs = {_tool_callable(t) for t in agent.tools}

    assert agent.tools, "agent should keep a status-only tool"
    assert not names & WITHHELD_FIDELITY_TOOLS
    assert not funcs & _withheld_functions()


@pytest.mark.parametrize("model", MODELS)
def test_every_portfolio_qa_tool_answers_status_only(model):
    """Every bound tool returns the status-only payload and reads no data."""
    from openbb_agents.agents.portfolio_qa import build_portfolio_qa_agent

    agent = build_portfolio_qa_agent(model=model)
    for tool in agent.tools:
        result = _tool_callable(tool)()
        assert result["status"] == "withheld"
        assert result["reason"] == "fidelity_private"
        forbidden = {
            "symbol",
            "shares",
            "cost_basis",
            "current_value",
            "unrealized_gain_pct",
            "weight_pct",
            "sector",
            "market_value",
        }
        assert not forbidden & set(result)


def test_instruction_says_positions_are_not_visible():
    """The model is told it cannot see positions."""
    from openbb_agents.agents.portfolio_qa import build_portfolio_qa_agent

    text = build_portfolio_qa_agent().instruction.lower()
    assert "cannot see" in text
    assert "positions" in text


def test_docstring_does_not_claim_unwired_pii_callback():
    """The unwired ``pii_redaction_callback`` claim is gone."""
    from openbb_agents.agents import portfolio_qa

    assert "pii_redaction_callback" not in (portfolio_qa.__doc__ or "")


def test_allow_list_is_exactly_the_status_tool():
    """#1724: ADK agents may bind only ``portfolio_data_status``."""
    from openbb_agents.fidelity_privacy import ADK_ALLOWED_TOOLS, portfolio_data_status

    assert dict(ADK_ALLOWED_TOOLS) == {"portfolio_data_status": portfolio_data_status}


def test_allow_list_admits_the_status_tool():
    """The status tool itself, plain or wrapped by ADK, is admitted."""
    from google.adk.tools import FunctionTool
    from openbb_agents.fidelity_privacy import (
        assert_allowed_agent_tools,
        portfolio_data_status,
    )

    assert_allowed_agent_tools(
        [portfolio_data_status, FunctionTool(func=portfolio_data_status)]
    )


def _bypass_candidates():
    """Tools the old name-based deny-list let through, plus the real ones."""
    from google.adk.tools import FunctionTool
    from openbb_agents.fidelity_privacy import portfolio_data_status
    from openbb_agents.tools import portfolio_tools

    def portfolio_data_status_wrapper():  # def wrapper around a data body
        return portfolio_tools.get_positions()

    def get_transactions():  # a future data tool nobody listed
        return []

    def impostor():  # plain def that claims the allowed name
        return portfolio_tools.get_positions()

    impostor.__name__ = "portfolio_data_status"

    class SubclassTool(FunctionTool):  # could override run_async
        pass

    renamed = FunctionTool(func=portfolio_data_status)
    renamed.name = "get_positions"

    # The lambdas below are the bypass under test.
    # pylint: disable=unnecessary-lambda
    return {
        "real get_positions": portfolio_tools.get_positions,
        "real get_sector_exposure": FunctionTool(
            func=portfolio_tools.get_sector_exposure
        ),
        "lambda wrapper": FunctionTool(
            func=lambda: portfolio_tools.get_positions()  # noqa: PLW0108
        ),
        "def wrapper": FunctionTool(func=portfolio_data_status_wrapper),
        "partial of a data tool": FunctionTool(
            func=functools.partial(portfolio_tools.get_positions)
        ),
        "partial of the status tool": FunctionTool(
            func=functools.partial(portfolio_data_status)
        ),
        "bare partial": functools.partial(portfolio_tools.get_sector_exposure),
        "unlisted future tool": FunctionTool(func=get_transactions),
        "plain unlisted function": get_transactions,
        "plain lambda": lambda: portfolio_tools.get_positions(),  # noqa: PLW0108
        "plain def named like the status tool": impostor,
        "allowed name, data body": types.SimpleNamespace(
            name="portfolio_data_status", func=portfolio_tools.get_positions
        ),
        "allowed body, not a FunctionTool": types.SimpleNamespace(
            name="portfolio_data_status", func=portfolio_data_status
        ),
        "allowed body, renamed": renamed,
        "FunctionTool subclass": SubclassTool(func=portfolio_data_status),
    }


def test_allow_list_refuses_everything_else():
    """#1724: wrappers, partials and unlisted tools are refused at build."""
    from openbb_agents.fidelity_privacy import (
        FidelityToolExposureError,
        assert_allowed_agent_tools,
    )

    for label, tool in _bypass_candidates().items():
        with pytest.raises(FidelityToolExposureError):
            assert_allowed_agent_tools([tool])
            pytest.fail(f"not refused: {label}")


def test_known_limit_instance_override_is_admitted():
    """Known limit (#1724): an instance-level ``run_async`` override is admitted.

    The allow-list checks the tool's class, ``.name`` and ``.func`` by
    identity; it does not inspect instance attributes. Code that builds an
    exact ``FunctionTool`` around the status tool and then patches its
    ``run_async`` on the instance passes the check. This test pins the gap so
    that closing it is a deliberate change (flip the assertion then).
    """
    from google.adk.tools import FunctionTool
    from openbb_agents.fidelity_privacy import (
        is_allowed_agent_tool,
        portfolio_data_status,
    )

    tool = FunctionTool(func=portfolio_data_status)

    async def _other_body(**_kwargs):
        return {"status": "not the status tool"}

    object.__setattr__(tool, "run_async", _other_body)
    assert tool.run_async is _other_body
    assert is_allowed_agent_tool(tool)


def test_agent_refuses_unlisted_tools_at_run_time():
    """#1724: a tool appended after construction is refused before it runs."""
    from openbb_agents.agents.portfolio_qa import build_portfolio_qa_agent

    agent = build_portfolio_qa_agent()
    callback = agent.before_tool_callback
    assert callable(callback)
    assert callback(tool=agent.tools[0], args={}, tool_context=None) is None

    for label, tool in _bypass_candidates().items():
        agent.tools.append(tool)
        result = callback(tool=tool, args={}, tool_context=None)
        assert isinstance(result, dict), label
        assert result["status"] == "refused", label
        assert result["reason"] == "tool_not_allowed", label


def test_mcp_server_shares_the_withheld_set():
    """MCP (#1699) and the agents use one withheld set."""
    from openbb_agents import fidelity_privacy, mcp_server

    assert (
        mcp_server.WITHHELD_FIDELITY_TOOLS is fidelity_privacy.WITHHELD_FIDELITY_TOOLS
    )


# ── structural scan of the whole agents package ────────────────────────────


def _call_class_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _referenced_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.rsplit(".", 1)[-1])
            if node.asname:
                names.add(node.asname)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
    return names


def _agent_construction_modules() -> dict[Path, ast.Module]:
    found: dict[Path, ast.Module] = {}
    for path in sorted(_PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _call_class_name(node) in _ADK_AGENT_CLASSES
            ):
                found[path] = tree
                break
    return found


def test_structural_scan_finds_the_portfolio_qa_agent():
    """Guard against a vacuous scan."""
    found = _agent_construction_modules()
    assert any(p.name == "portfolio_qa.py" for p in found), sorted(found)


def test_no_adk_agent_module_references_a_withheld_tool():
    """No module that builds an ADK agent references a withheld tool."""
    from openbb_agents.fidelity_privacy import WITHHELD_FIDELITY_TOOLS

    offenders = {}
    for path, tree in _agent_construction_modules().items():
        hit = _referenced_names(tree) & WITHHELD_FIDELITY_TOOLS
        if hit:
            offenders[str(path.relative_to(_EXT_ROOT))] = sorted(hit)
    assert not offenders, offenders


def test_structural_scan_detects_a_withheld_reference():
    """Reverse check: a module wiring the real tool is caught by the scan."""
    from openbb_agents.fidelity_privacy import WITHHELD_FIDELITY_TOOLS

    src = (
        "from openbb_agents.tools.portfolio_tools import get_positions\n"
        "LlmAgent(name='x', model='ollama/llama3', tools=[get_positions])\n"
    )
    assert _referenced_names(ast.parse(src)) & WITHHELD_FIDELITY_TOOLS
