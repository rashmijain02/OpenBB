"""Registration and capability-policy tests of snaptrade_cached (#1562, FS-021).

* the provider is DB-only: no credentials, no fmp ``base_cached`` TTL/fallback
  wrappers, no network client imports;
* each fetcher is a provider-specific model, so it can never join a shared
  OpenBB route next to an upstream provider;
* every endpoint declares its AI/model policy, and Fidelity financial data is
  ``private_no_model`` and not MCP-inventoried;
* the worker-only SnapTrade adapter is never registered as a provider, and no
  core router (HTTP/MCP route) is registered by default.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import ast
from pathlib import Path

import openbb_snaptrade_cached
import tomllib
from openbb_snaptrade_cached import capability_policy, snaptrade_cached_provider
from portfolio_utils import ai_privacy

PKG = Path(openbb_snaptrade_cached.__file__).resolve().parent
PROVIDER_ROOT = PKG.parent
PROVIDERS = PROVIDER_ROOT.parent
CORE_STANDARD_MODELS = (
    PROVIDERS.parent / "core" / "openbb_core" / "provider" / "standard_models"
)
FORBIDDEN_IMPORTS = (
    "openbb_fmp",
    "openbb_fmp_cached",
    "requests",
    "httpx",
    "aiohttp",
    "urllib.request",
    "snaptrade_client",
    "portfolio_utils.snaptrade",
    "portfolio_utils.snaptrade_cache",
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
    return names


def test_provider_is_db_only_with_no_credentials():
    assert snaptrade_cached_provider.name == "snaptrade_cached"
    assert not snaptrade_cached_provider.credentials


def test_no_module_imports_a_network_client_or_fmp_cache_wrapper():
    offenders = {}
    for path in PKG.rglob("*.py"):
        bad = sorted(
            n
            for n in _imports(path)
            if any(n == f or n.startswith(f + ".") for f in FORBIDDEN_IMPORTS)
        )
        if bad:
            offenders[path.name] = bad
    assert offenders == {}


def test_fetchers_are_not_fmp_base_cached_subclasses():
    for fetcher in snaptrade_cached_provider.fetcher_dict.values():
        modules = {cls.__module__ for cls in fetcher.__mro__}
        assert not any(m.startswith("openbb_fmp") for m in modules), fetcher


def test_models_are_provider_specific_never_shared_standard_routes():
    standard = {p.stem for p in CORE_STANDARD_MODELS.glob("*.py")}
    standard_names = {"".join(w.title() for w in s.split("_")) for s in standard}
    keys = set(snaptrade_cached_provider.fetcher_dict)
    assert keys == {
        "SnapTradeCachedAccounts",
        "SnapTradeCachedPositions",
        "SnapTradeCachedBalances",
        "SnapTradeCachedActivities",
    }
    assert not keys & standard_names


def test_every_endpoint_declares_a_private_no_model_policy():
    policies = capability_policy.ENDPOINT_POLICIES
    assert set(policies) == set(snaptrade_cached_provider.fetcher_dict)
    for model, policy in policies.items():
        assert policy.model_policy == ai_privacy.PRIVATE_NO_MODEL, model
        assert policy.mcp_inventory is False, model
        assert policy.ai_retrieval is False, model
        assert policy.lineage == ("openbb_portfolio",), model


def test_policy_lookup_fails_closed_for_unknown_models():
    policy = capability_policy.policy_for("SomethingNew")
    assert policy.model_policy == ai_privacy.PRIVATE_NO_MODEL
    assert policy.mcp_inventory is False and policy.ai_retrieval is False
    assert capability_policy.ai_allowed("SnapTradeCachedPositions") is False
    assert capability_policy.ai_allowed("SomethingNew") is False


def test_route_prefix_is_reserved_for_the_policy_deny_rule():
    assert capability_policy.ROUTE_PREFIX == "/api/v1/snaptrade_cached/"


def _entry_points(pyproject: Path) -> dict[str, dict[str, str]]:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return data.get("tool", {}).get("poetry", {}).get("plugins", {})


def test_provider_registers_no_router_by_default():
    plugins = _entry_points(PROVIDER_ROOT / "pyproject.toml")
    assert plugins == {
        "openbb_provider_extension": {
            "snaptrade_cached": "openbb_snaptrade_cached:snaptrade_cached_provider"
        }
    }


def test_worker_only_adapter_is_never_registered_as_a_provider():
    found = []
    for pyproject in PROVIDERS.glob("*/pyproject.toml"):
        for group, entries in _entry_points(pyproject).items():
            for name, target in entries.items():
                if name == "snaptrade" or target.startswith(
                    ("portfolio_utils.snaptrade:", "portfolio_utils.snaptrade.")
                ):
                    found.append((pyproject.parent.name, group, name))
    assert found == []
    assert not (PROVIDERS / "snaptrade").exists()
