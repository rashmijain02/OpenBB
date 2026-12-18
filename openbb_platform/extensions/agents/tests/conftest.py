"""Resolve first-party packages to the checkout under test (#1724).

``.venv_portfolio`` holds editable installs that point at one checkout. When
these tests run from another git worktree, ``openbb_mcp_server`` and
``openbb_techtrade`` would otherwise import from that other checkout, so a
change under review could pass or fail against stale code. Putting this
checkout's package directories first on ``sys.path`` makes every import in the
agents suite resolve here, with no per-run ``PYTHONPATH`` override.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
_EXTENSIONS = _REPO_ROOT / "openbb_platform" / "extensions"

# Directory on sys.path -> the top-level package it provides.
_PACKAGE_DIRS = {
    _EXTENSIONS / "agents": "openbb_agents",
    _EXTENSIONS / "mcp_server": "openbb_mcp_server",
    _EXTENSIONS / "techtrade": "openbb_techtrade",
    _EXTENSIONS / "portfolio_intel": "openbb_portfolio_intel",
}


def _from_this_checkout(module) -> bool:
    file = getattr(module, "__file__", None)
    if not file:
        return False
    return Path(file).resolve().is_relative_to(_REPO_ROOT)


def _prefer_this_checkout() -> None:
    for directory, package in reversed(list(_PACKAGE_DIRS.items())):
        if not (directory / package).is_dir():
            continue
        path = str(directory)
        if path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)
        loaded = sys.modules.get(package)
        if loaded is not None and not _from_this_checkout(loaded):
            # Imported from another checkout before this conftest ran: drop
            # it so the next import resolves here.
            for name in [n for n in sys.modules if n.split(".")[0] == package]:
                del sys.modules[name]
    root = str(_REPO_ROOT)
    if root not in sys.path:
        # Repo-level helpers (``scripts``) imported by some tests.
        sys.path.append(root)


_prefer_this_checkout()
