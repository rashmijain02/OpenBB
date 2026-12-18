"""#1723: no Fidelity data in AI context, for every ADK agent and every model.

Owner rule D5 ("no Fidelity data in AI context") is not limited to remote
models, so the guard runs for local (``ollama/*``) models too. Offline: no
LLM, network or database is touched.
"""

from __future__ import annotations

import ast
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
        self.name = func.__name__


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


def test_guard_rejects_real_fidelity_tools():
    """The guard itself is load-bearing: real tools must be refused."""
    from google.adk.tools import FunctionTool
    from openbb_agents.fidelity_privacy import (
        FidelityToolExposureError,
        assert_no_fidelity_tools,
    )
    from openbb_agents.tools import portfolio_tools

    for fn in (portfolio_tools.get_positions, portfolio_tools.get_sector_exposure):
        with pytest.raises(FidelityToolExposureError):
            assert_no_fidelity_tools([FunctionTool(func=fn)])
        with pytest.raises(FidelityToolExposureError):
            assert_no_fidelity_tools([fn])

    def get_positions():  # same name, different body: still refused
        return []

    with pytest.raises(FidelityToolExposureError):
        assert_no_fidelity_tools([FunctionTool(func=get_positions)])

    # Real data body exposed under a harmless-looking name: still refused.
    alias = types.SimpleNamespace(
        name="portfolio_summary", func=portfolio_tools.get_sector_exposure
    )
    with pytest.raises(FidelityToolExposureError):
        assert_no_fidelity_tools([alias])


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
