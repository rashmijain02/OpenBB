"""Offline isolation for the snaptrade_cached provider tests (#1562, FS-021).

Reuses the FS-006 socket block, temp HOME and dead ``DB_*``/``MYSQL_*``
fixture (``portfolio_utils/tests/snaptrade/isolation.py``), loaded by path so
this suite does not depend on the ``portfolio_utils`` test package layout.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# The provider and its in-tree dependency ``portfolio_utils`` are not installed
# in the portfolio venv (local CI per-package runs, the MCP coverage "head
# evidence" step and a plain ``pytest tests`` from the provider directory all
# run without them), so put both on ``sys.path`` before any test module loads.
_PROVIDER_ROOT = Path(__file__).resolve().parents[1]
_PORTFOLIO_UTILS = _PROVIDER_ROOT.parents[1] / "tools" / "portfolio_utils"
for _root in (_PORTFOLIO_UTILS, _PROVIDER_ROOT):
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

_ISOLATION = (
    Path(__file__).resolve().parents[3]
    / "tools"
    / "portfolio_utils"
    / "tests"
    / "snaptrade"
    / "isolation.py"
)
_spec = importlib.util.spec_from_file_location("_fs006_isolation", _ISOLATION)
assert _spec and _spec.loader, _ISOLATION  # nosec B101
isolation = importlib.util.module_from_spec(_spec)
sys.modules["_fs006_isolation"] = isolation
_spec.loader.exec_module(isolation)

isolated_network_and_db = isolation.isolated_network_and_db


@pytest.fixture(autouse=True)
def _offline(request):
    """Socket block + temp HOME + dead DB for every provider test."""
    request.getfixturevalue("isolated_network_and_db")
