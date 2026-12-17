"""Import boundary: reader/provider code can never import the worker adapter.

``portfolio_utils.snaptrade`` holds signing keys and talks to the network. The
DB-only readers (``portfolio_db``, ``snaptrade_cache``) and every OpenBB
provider must stay unable to reach it, so a cache miss can never turn into a
live brokerage call (NFR-003, PRD sec 14).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PKG_ROOT = Path(__file__).resolve().parents[2] / "portfolio_utils"
PLATFORM_ROOT = Path(__file__).resolve().parents[4]
ADAPTER_SRC = PKG_ROOT / "snaptrade"

FORBIDDEN_PREFIX = "portfolio_utils.snaptrade"


def _reader_roots() -> list[Path]:
    return [
        PKG_ROOT / "portfolio_db",
        PKG_ROOT / "snaptrade_cache",
        PLATFORM_ROOT / "providers",
    ]


def _module_name(path: Path) -> str | None:
    try:
        rel = path.relative_to(PKG_ROOT.parent)
    except ValueError:
        return None
    return ".".join(rel.with_suffix("").parts)


def _is_forbidden(name: str) -> bool:
    return name == FORBIDDEN_PREFIX or name.startswith(FORBIDDEN_PREFIX + ".")


def violations_in(path: Path) -> list[str]:
    """Return forbidden imports (absolute, relative or dynamic) in one file."""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    module = _module_name(path)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if _is_forbidden(a.name)]
        elif isinstance(node, ast.ImportFrom):
            target = node.module or ""
            if node.level and module:
                base = module.split(".")[: -node.level]
                target = ".".join([*base, target] if target else base)
            names = [target] + [f"{target}.{a.name}" for a in node.names]
            found += [n for n in names[:1] if _is_forbidden(n)]
            if not _is_forbidden(target):
                found += [n for n in names[1:] if _is_forbidden(n)]
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _is_forbidden(node.value.strip())
        ):
            found.append(node.value)
    return found


def _python_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [
        p
        for p in root.rglob("*.py")
        if "tests" not in p.parts and ".venv" not in str(p)
    ]


def test_reader_and_provider_packages_do_not_import_the_adapter() -> None:
    offenders = {}
    for root in _reader_roots():
        for path in _python_files(root):
            hits = violations_in(path)
            if hits:
                offenders[str(path.relative_to(PLATFORM_ROOT))] = hits
    assert offenders == {}


def test_scan_actually_covers_the_provider_tree() -> None:
    assert len(_python_files(PLATFORM_ROOT / "providers")) > 50


@pytest.mark.parametrize(
    "rel,source",
    [
        ("portfolio_db/read_api.py", "import portfolio_utils.snaptrade\n"),
        ("portfolio_db/read_api.py", "from portfolio_utils.snaptrade import x\n"),
        ("portfolio_db/read_api.py", "from portfolio_utils import snaptrade\n"),
        ("portfolio_db/read_api.py", "from ..snaptrade.client import C\n"),
        ("portfolio_db/read_api.py", "from .. import snaptrade\n"),
        (
            "snaptrade_cache/repo.py",
            "import importlib\nimportlib.import_module('portfolio_utils.snaptrade')\n",
        ),
    ],
)
def test_scanner_detects_planted_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str, source: str
) -> None:
    fake_pkg = tmp_path / "portfolio_utils"
    target = fake_pkg / rel
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    monkeypatch.setattr(__import__(__name__, fromlist=["x"]), "PKG_ROOT", fake_pkg)
    assert violations_in(target)


@pytest.mark.parametrize(
    "source",
    [
        "from portfolio_utils.snaptrade_cache import repo\n",
        "from ..snaptrade_cache import repo\n",
        "import portfolio_utils.portfolio_db\n",
    ],
)
def test_scanner_allows_cache_and_db_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    fake_pkg = tmp_path / "portfolio_utils"
    target = fake_pkg / "portfolio_db" / "read_api.py"
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    monkeypatch.setattr(__import__(__name__, fromlist=["x"]), "PKG_ROOT", fake_pkg)
    assert violations_in(target) == []


def test_adapter_does_not_depend_on_the_sdk_or_third_party_http() -> None:
    banned = ("snaptrade_client", "requests", "httpx", "urllib3", "aiohttp")
    for path in _python_files(ADAPTER_SRC):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            for name in names:
                assert name.split(".")[0] not in banned, (path.name, name)
