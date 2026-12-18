"""#1724 follow-ups: direct-caller error handling and worktree package resolution.

Offline: no LLM, network or database is touched. All data is synthetic.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

_EXT_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _EXT_ROOT.parents[2]
sys.path.insert(0, str(_EXT_ROOT))

_LEAKY = "C:/private/profile_provider.py"


def _fail_profile(*_args, **_kwargs):
    raise ModuleNotFoundError(_LEAKY)


@pytest.fixture(name="frame")
def _frame():
    return pd.DataFrame([{"symbol": "SYNTH", "total_current_value": 10.0}])


@pytest.fixture(name="failing_provider")
def _failing_provider(monkeypatch):
    import openbb

    monkeypatch.setattr(
        openbb,
        "obb",
        SimpleNamespace(equity=SimpleNamespace(profile=_fail_profile)),
        raising=False,
    )


def test_profile_failure_reaches_direct_callers(frame, failing_provider):
    """A provider failure raises; it never becomes an 'Unknown' sector row."""
    from openbb_agents.tools import portfolio_tools

    with pytest.raises(ModuleNotFoundError):
        portfolio_tools.get_sector_exposure(_fetch=lambda: frame)


def test_profile_failure_is_sanitised_at_the_error_boundary(frame, failing_provider):
    """Wrapped by the MCP error boundary, the real body leaks no path."""
    from openbb_agents.mcp_server import _call_tool_safe
    from openbb_agents.tools import portfolio_tools

    descriptor = {
        "name": "get_sector_exposure",
        "fn": portfolio_tools.get_sector_exposure,
    }
    texts, is_error = _call_tool_safe(descriptor, arguments={"_fetch": lambda: frame})
    assert is_error is True
    assert json.loads(texts[0]) == {
        "error": "tool_failed",
        "tool": "get_sector_exposure",
    }
    assert "private" not in texts[0]


@pytest.mark.parametrize(
    "module",
    ["openbb_agents", "openbb_mcp_server", "openbb_techtrade"],
)
def test_first_party_packages_resolve_to_this_checkout(module):
    """Tests import the checkout under test, not another worktree's install."""
    mod = importlib.import_module(module)
    path = Path(mod.__file__).resolve()
    assert path.is_relative_to(_REPO_ROOT.resolve()), (module, str(path))
