"""#1689: no MCP profile can reach Fidelity facts or Fidelity-derived analytics.

Owner rule (2026-12-17): MCP shows status, coverage and freshness only.
Fidelity facts (positions, weights, values, returns, cost basis, snapshots,
ESPP) and analytics computed from Fidelity positions (x-ray, look-through,
concentration, what-if, attribution, risk, the held flag, ``/tt/position``)
are private in every profile.

The tests enumerate the real surfaces instead of a hand list of tools:

* every reviewed operation in the policy catalog, per profile;
* every tool a real MCP server registers and lists, per profile, with the
  Portfolio and Intelligence adapters enabled;
* the handler of every listed Portfolio and Intelligence tool, inspected
  through its AST for portfolio-scope parameters and position readers;
* every other listed tool (core scope: cache jobs, cache observability,
  prompts, story tools), classified and, where it can return job or cache
  state, called against a fixture job store whose runs carry sentinel held
  tickers and holdings counts.

Only the allowlists below may be admitted under the withheld prefixes.
"""

import ast
import inspect
import json
import os
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

from openbb_core.api.auth.user import authenticate_user  # noqa: E402
from openbb_core.api.dependency.jobs import get_job_service  # noqa: E402
from openbb_core.app.jobs.models import JobResult  # noqa: E402
from openbb_core.app.jobs.registry import JobRegistry  # noqa: E402
from openbb_core.app.jobs.sqlite_store import SqliteJobStore  # noqa: E402
from openbb_core.app.service.job_service import JobService  # noqa: E402
from openbb_mcp_server import story_adapters  # noqa: E402
from openbb_mcp_server.adapters.portfolio import (  # noqa: E402
    APPROVED_PORTFOLIO_PATHS,
    compose_portfolio_app,
)
from openbb_mcp_server.adapters.portfolio_intel import (  # noqa: E402
    _tool_name as intelligence_tool_name,
)
from openbb_mcp_server.app.app import create_mcp_server  # noqa: E402
from openbb_mcp_server.models.settings import MCPSettings  # noqa: E402
from openbb_mcp_server.service.exposure_policy import ExposurePolicy  # noqa: E402
from openbb_portfolio import canonical, portfolio_router  # noqa: E402
from openbb_portfolio_intel.widget_backend.main import (  # noqa: E402
    app as intelligence_app,
)
from portfolio_utils.jobs import get_job_definitions  # noqa: E402

PROFILES = ("platform-standard", "portfolio-read", "portfolio-ops")
PORTFOLIO_PROFILES = ("portfolio-read", "portfolio-ops")

# Path families that hold Fidelity facts or compute from Fidelity positions.
WITHHELD_PREFIXES = (
    "/portfolio/",
    "/espp/",
    "/advisor/",
    "/connectors/",
    "/owner/",
    "/pi/",
    "/tt/position",
    "/tt/watchlist/signals",
    "/api/v1/snaptrade_cached/",
)

# Status, coverage and freshness reads: no amounts, quantities, weights,
# symbols held, returns, cost basis or derived metrics.
STATUS_ALLOWLIST = {
    "/pi/health/providers": set(PROFILES),
    "/pi/context/provenance": set(PROFILES),
    **{
        path: {"portfolio-ops"}
        for path in (
            "/pi/ops/cache/kpis",
            "/pi/ops/cache/summary",
            "/pi/ops/coverage",
            "/pi/ops/freshness",
            "/pi/ops/jobs",
            "/pi/ops/mcp",
            "/pi/ops/plan-limited",
            "/pi/ops/readiness",
            "/pi/ops/warming",
        )
    },
}
# Public per-symbol market data for a caller-chosen ticker. No basket,
# account or owner input, no position read (checked below through the AST).
PUBLIC_SYMBOL_ALLOWLIST = {
    path: set(PROFILES)
    for path in (
        "/pi/context/symbol",
        "/pi/equity/analyst-forecasts",
        "/pi/equity/charting",
        "/pi/equity/company-filings",
        "/pi/equity/competitors",
        "/pi/equity/complementary",
        "/pi/equity/dividend-payment",
        "/pi/equity/earnings-history",
        "/pi/equity/earnings-transcripts",
        "/pi/equity/financials",
        "/pi/equity/header",
        "/pi/equity/insider-trading",
        "/pi/equity/institutional-ownership",
        "/pi/equity/key-stats",
        "/pi/equity/management-team",
        "/pi/equity/peer-multiples",
        "/pi/equity/price-history",
        "/pi/equity/price-performance",
        "/pi/equity/price-target-history",
        "/pi/equity/revenue-business-line",
        "/pi/equity/revenue-geography",
        "/pi/equity/statements",
        "/pi/equity/stock-ownership",
        "/pi/equity/stock-splits",
        "/pi/equity/technicals",
    )
}
ALLOWLIST = {**STATUS_ALLOWLIST, **PUBLIC_SYMBOL_ALLOWLIST}

# Inputs that select an owner, account or basket, so the handler reads positions.
SCOPE_PARAMETERS = frozenset(
    {"basket_id", "account_id", "owner", "account", "user_id", "owners", "accounts"}
)
# Names whose call or reference reads Fidelity positions or ESPP data.
POSITION_READERS = frozenset(
    {
        "resolve_scope",
        "resolve_basket",
        "held_symbols",
        "scope_params",
        "MySqlPortfolioStore",
        "get_portfolio_basket_df",
        "get_all_basket_snapshots_df",
        "get_espp_df",
        "get_positions_df",
        "Portfolio_Positions",
    }
)

# Every tool the parity audit (#1687, section 4.1) named, by MCP name.
AUDIT_NAMED_TOOLS = {
    "portfolio_portfolio_summary": "/portfolio/summary",
    "portfolio_portfolio_performance": "/portfolio/performance",
    "portfolio_portfolio_snapshots": "/portfolio/snapshots",
    "portfolio_espp_purchases": "/espp/purchases",
    "intelligence_pi_xray_sector": "/pi/xray/sector",
    "intelligence_pi_xray_country": "/pi/xray/country",
    "intelligence_pi_lookthrough_top25": "/pi/lookthrough/top25",
    "intelligence_pi_concentration": "/pi/concentration",
    "intelligence_pi_whatif": "/pi/whatif",
    "intelligence_pi_whatif_card": "/pi/whatif/card",
    "intelligence_pi_attribution": "/pi/attribution",
    "intelligence_pi_risk_dashboard": "/pi/risk/dashboard",
    "intelligence_pi_risk_vol": "/pi/risk/vol",
    "intelligence_pi_paper_blotter": "/pi/paper/blotter",
    "intelligence_pi_context_book": "/pi/context/book",
    "intelligence_pi_etf_overlap": "/pi/etf_overlap",
    "intelligence_pi_equity_basket_analyst_consensus": (
        "/pi/equity/basket-analyst-consensus"
    ),
    "intelligence_tt_watchlist_signals": "/tt/watchlist/signals",
    "intelligence_tt_position_signal_card": "/tt/position/signal-card",
    "intelligence_tt_position_plan_card": "/tt/position/plan-card",
    "intelligence_tt_position_order_legs": "/tt/position/order-legs",
    "intelligence_tt_position_simulate": "/tt/position/simulate",
}
SENTINEL = "SYNTHFIDELITY"
CREDENTIALS = ("synthetic-user", "x" * 32)
# Holdings-derived counts planted in the fixture job results.
SENTINEL_COUNTS = ("987651", "987652", "987653")

# Listed tools that map to no Portfolio or Intelligence route, by review.
CACHE_JOB_TOOLS = frozenset(
    {
        "cache_jobs_definitions",
        "cache_jobs_health",
        "cache_jobs_run",
        "cache_jobs_trigger_position_history",
        "cache_jobs_trigger_etf_holdings",
    }
)
# Aggregate cache metadata, PDP status counts (#1690) and prompt plumbing.
STATUS_TOOLS = frozenset(
    {"cache_health", "cache_coverage", "pdp_status", "list_prompts"}
)
PROMPT_TOOLS = frozenset({"get_prompt"})
# Story tools compute over caller-supplied inputs; their modules are scanned.
STORY_PREFIX = "story_"


def _withheld(path: str) -> bool:
    return path.startswith(WITHHELD_PREFIXES)


def _admitted(policy: ExposurePolicy, profile: str) -> set[str]:
    return {
        path
        for _scope, method, path in policy.reviewed_operations
        if _withheld(path) and policy.is_operation_admitted(method, path, profile)
    }


def _settings(profile: str) -> MCPSettings:
    return MCPSettings(
        api_prefix="/api/v1",
        capability_profile=profile,
        enable_intelligence_adapter=profile in PORTFOLIO_PROFILES,
        enable_maintenance_operations=profile == "portfolio-ops",
        default_tool_categories=["all"],
        default_skills_dir=None,
    )


def _server(profile: str):
    return create_mcp_server(_settings(profile), FastAPI(), auth=CREDENTIALS)


def _route_by_tool() -> dict[str, APIRoute]:
    """Map every Portfolio and Intelligence MCP tool name to its source route."""
    routes: dict[str, APIRoute] = {}
    for route in intelligence_app.router.routes:
        if isinstance(route, APIRoute) and route.path.startswith(("/pi/", "/tt/")):
            routes[intelligence_tool_name(route.path)] = route
    for route in portfolio_router.router.routes:
        if isinstance(route, APIRoute):
            name = f"portfolio_{route.path.strip('/').replace('/', '_')}"
            routes[name] = route
    return routes


def _reads_positions(route: APIRoute) -> set[str]:
    """Return scope parameters and position readers in a handler's AST."""
    found = set(inspect.signature(route.endpoint).parameters) & SCOPE_PARAMETERS
    tree = ast.parse(textwrap.dedent(inspect.getsource(route.endpoint)))
    return found | _position_readers(tree)


def _position_readers(tree: ast.AST) -> set[str]:
    """Return position-reader names referenced anywhere in a syntax tree."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in POSITION_READERS:
            found.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in POSITION_READERS:
            found.add(node.attr)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "Portfolio_Positions" in node.value
        ):
            found.add("Portfolio_Positions")
    return found


# --- policy: every reviewed operation, every profile ------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_policy_admits_only_the_allowlist_under_withheld_prefixes(profile):
    """The policy catalog admits exactly the reviewed status/symbol paths."""
    policy = ExposurePolicy.load()
    expected = {path for path, profiles in ALLOWLIST.items() if profile in profiles}
    assert _admitted(policy, profile) == expected


def test_policy_catalog_still_reviews_the_withheld_operations():
    """The denial is real: the catalog still lists the private operations."""
    policy = ExposurePolicy.load()
    reviewed = {path for _s, _m, path in policy.reviewed_operations}
    assert set(AUDIT_NAMED_TOOLS.values()) <= reviewed
    for path in AUDIT_NAMED_TOOLS.values():
        decision = policy.classify_path("GET", path)
        assert decision.disposition == "restricted", path
        assert decision.admitted_profiles == (), path


def test_withheld_rule_is_deny_by_default_for_unreviewed_paths():
    """A new path under a withheld prefix matches the deny rule, not an admit."""
    policy = ExposurePolicy.load()
    for path in (
        "/portfolio/new_widget",
        "/espp/new_widget",
        "/pi/xray/new_view",
        "/pi/equity/basket-new",
        "/tt/position/new-card",
    ):
        scope = (
            "live-portfolio-custom"
            if path.startswith(("/portfolio/", "/espp/"))
            else "live-intelligence-custom"
        )
        winners = [
            rule for rule in policy.document.rules if rule.matches(scope, "GET", path)
        ]
        top = max(rule.priority for rule in winners)
        assert [r.id for r in winners if r.priority == top] == [
            "deny-fidelity-derived-default"
        ], path


# --- real MCP servers: every registered and listed tool, every profile ------


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("canonical_flag", [None, "1"])
async def test_no_listed_tool_can_reach_fidelity_data(
    profile, canonical_flag, monkeypatch
):
    """Enumerate every listed tool; none may map to a withheld, non-allowlisted path."""
    if canonical_flag is None:
        monkeypatch.delenv(canonical.ENABLE_ENV, raising=False)
    else:
        monkeypatch.setenv(canonical.ENABLE_ENV, canonical_flag)
    with (
        patch("openbb_portfolio_intel.widget_backend._app._warm_openbb"),
        patch("openbb_portfolio_intel.widget_backend._app._register_health_probers"),
    ):
        mcp = _server(profile)
        names = {tool.name for tool in await mcp.list_tools()}
    routes = _route_by_tool()
    listed_paths = {routes[name].path for name in names if name in routes}
    leaked = {
        path for path in listed_paths if _withheld(path) and path not in ALLOWLIST
    }
    assert not leaked
    assert names.isdisjoint(AUDIT_NAMED_TOOLS)
    readers = {
        name: found
        for name in names
        if name in routes and (found := _reads_positions(routes[name]))
    }
    assert not readers
    if profile in PORTFOLIO_PROFILES:
        # The enumeration is not vacuous: the adapters did register tools.
        allowed = {p for p, profiles in ALLOWLIST.items() if profile in profiles}
        assert allowed <= listed_paths
        assert "portfolio_stock_profile" in names


def test_ast_check_detects_every_position_reading_handler():
    """The handler inspection flags the known Fidelity readers (not vacuous)."""
    routes = _route_by_tool()
    for name in (
        "intelligence_pi_xray_sector",
        "intelligence_pi_concentration",
        "intelligence_pi_equity_basket_analyst_consensus",
        "intelligence_tt_watchlist_signals",
        "portfolio_portfolio_summary",
        "portfolio_espp_purchases",
    ):
        assert _reads_positions(routes[name]), name


def test_allowlisted_handlers_take_no_scope_and_read_no_positions():
    """Every allowlisted Intelligence handler is free of portfolio scope."""
    by_path = {
        route.path: route
        for route in intelligence_app.router.routes
        if isinstance(route, APIRoute)
    }
    assert set(ALLOWLIST) <= set(by_path)
    for path in ALLOWLIST:
        assert not _reads_positions(by_path[path]), path


# --- Portfolio composition: independent of PORTFOLIO_WIDGETS_CANONICAL ------


@pytest.mark.parametrize("canonical_flag", [None, "1", "0"])
def test_portfolio_composition_ignores_the_canonical_flag(canonical_flag, monkeypatch):
    """No /portfolio/ or /espp/ route is composed, flag on or off."""
    if canonical_flag is None:
        monkeypatch.delenv(canonical.ENABLE_ENV, raising=False)
    else:
        monkeypatch.setenv(canonical.ENABLE_ENV, canonical_flag)
    composed = {
        route.path
        for route in compose_portfolio_app(FastAPI()).router.routes
        if isinstance(route, APIRoute)
    }
    assert composed == set(APPROVED_PORTFOLIO_PATHS)
    assert not any(path.startswith(("/portfolio/", "/espp/")) for path in composed)


# --- targeted: each audit-named tool is refused through MCP -----------------


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", PORTFOLIO_PROFILES)
@pytest.mark.parametrize("tool", sorted(AUDIT_NAMED_TOOLS))
async def test_audit_named_tool_is_refused(profile, tool):
    """A direct call to each audit-named tool is denied and never runs."""
    import pandas as pd  # pylint: disable=import-outside-toplevel

    frame = pd.DataFrame([{"symbol": SENTINEL, "total_current_value": 1.0}])
    with (
        patch("openbb_portfolio_intel.widget_backend._app._warm_openbb"),
        patch("openbb_portfolio_intel.widget_backend._app._register_health_probers"),
        patch.object(portfolio_router, "get_portfolio_basket_df", return_value=frame),
        patch.object(portfolio_router, "get_espp_df", return_value=frame),
        patch.object(
            portfolio_router, "get_all_basket_snapshots_df", return_value=frame
        ),
    ):
        mcp = _server(profile)
        with pytest.raises(Exception) as caught:
            await mcp.call_tool(tool, {})
    assert SENTINEL not in str(caught.value)


# --- every listed tool, core scope included ---------------------------------

FIXTURE_TIME = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)


def _fixture_job_service(tmp_path: Path) -> tuple[JobService, dict[str, str]]:
    """Return a job store whose finished runs carry sentinel holdings."""
    service = JobService(
        store=SqliteJobStore(tmp_path / "jobs.db"),
        registry=JobRegistry(get_job_definitions()),
        schedules_enabled=False,
        reconcile_now=FIXTURE_TIME,
    )
    runs: dict[str, str] = {}

    def _finish(name: str, key: str, params: dict, result=None, error=None) -> str:
        queued = service.enqueue(name, params, idempotency_key=f"mcp:{name}:{key}")
        claimed = service.claim_next("fixture-worker")
        assert claimed is not None and claimed.run_id == queued.run_id
        if error is not None:
            service.fail(queued.run_id, error)
        else:
            service.complete(queued.run_id, result)
        return queued.run_id

    runs["position_history"] = _finish(
        "portfolio.position_history",
        "sentinel",
        {"symbols": [SENTINEL], "years": 5, "skip_holiday_prestep": False},
        JobResult(
            summary={
                "requested_symbols": int(SENTINEL_COUNTS[0]),
                "success_count": int(SENTINEL_COUNTS[1]),
                "failed_count": 1,
                "readiness": {
                    "target_date": "2026-12-15",
                    "missing_price_symbol_count": 1,
                    "stale_price_symbol_count": 0,
                    "data_status": "STALE",
                },
            },
            warnings=[
                f"{SENTINEL}: HTTP 500",
                f"1 symbol(s) with missing price data: {SENTINEL}",
            ],
        ),
    )
    runs["etf_holdings"] = _finish(
        "portfolio.etf_holdings",
        "sentinel",
        {"etfs": [SENTINEL], "skip_portfolio": False},
        JobResult(
            summary={
                "spdr_count": 11,
                "portfolio_etf_count": int(SENTINEL_COUNTS[2]),
                "requested": int(SENTINEL_COUNTS[2]) + 11,
            },
            warnings=[f"1 of 12 ETF(s) failed to refresh: {SENTINEL}"],
        ),
    )
    runs["failed"] = _finish(
        "portfolio.position_history",
        "sentinel-failed",
        {"symbols": [SENTINEL]},
        error=RuntimeError(f"price fetch failed for {SENTINEL}"),
    )
    return service, runs


def _source_app(service: JobService) -> FastAPI:
    source = FastAPI()
    source.dependency_overrides[get_job_service] = lambda: service
    source.dependency_overrides[authenticate_user] = lambda: None
    return source


def _text(result) -> str:
    """Serialize every part of an MCP tool result."""
    parts = [str(result)]
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        parts.append(json.dumps(structured, default=str))
    for item in getattr(result, "content", None) or []:
        parts.append(str(getattr(item, "text", item)))
    return "\n".join(parts)


def _assert_no_holdings(text: str, tool: str) -> None:
    assert SENTINEL not in text, tool
    for count in SENTINEL_COUNTS:
        assert count not in text, (tool, count)


def _story_modules_reading_positions() -> dict[str, set[str]]:
    root = Path(story_adapters.__file__).parent
    found: dict[str, set[str]] = {}
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        hits = _position_readers(tree) | {
            name
            for name in imports
            if name == "openbb_portfolio"
            or name.startswith(("openbb_portfolio.", "portfolio_utils"))
        }
        if hits:
            found[path.name] = hits
    return found


def test_story_tools_read_no_positions():
    """No story adapter module reads positions or imports the portfolio stores."""
    assert not _story_modules_reading_positions()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", PROFILES)
async def test_every_listed_tool_is_reviewed_and_withholds_holdings(profile, tmp_path):
    """Every listed tool is classified; job/cache tools never return holdings.

    Routed Portfolio/Intelligence tools are covered by the path and AST checks
    above and story tools by the module scan. Every other listed tool is
    called here against fixture runs carrying sentinel held tickers and
    holdings counts, including a trigger whose idempotency key resolves to a
    finished run.
    """
    service, runs = _fixture_job_service(tmp_path)
    with (
        patch("openbb_portfolio_intel.widget_backend._app._warm_openbb"),
        patch("openbb_portfolio_intel.widget_backend._app._register_health_probers"),
    ):
        mcp = create_mcp_server(
            _settings(profile), _source_app(service), auth=CREDENTIALS
        )
        names = {tool.name for tool in await mcp.list_tools()}
        routed = set(_route_by_tool())
        unreviewed = {
            name
            for name in names
            if name not in routed
            and name not in CACHE_JOB_TOOLS | STATUS_TOOLS | PROMPT_TOOLS
            and not name.startswith(STORY_PREFIX)
        }
        assert not unreviewed

        calls: list[tuple[str, dict]] = [
            (name, {}) for name in sorted(names & (STATUS_TOOLS | CACHE_JOB_TOOLS))
        ]
        if "cache_jobs_run" in names:
            calls = [c for c in calls if c[0] != "cache_jobs_run"]
            calls += [("cache_jobs_run", {"run_id": rid}) for rid in runs.values()]
        for name in names & {
            "cache_jobs_trigger_position_history",
            "cache_jobs_trigger_etf_holdings",
        }:
            calls.append((name, {"params": {}, "idempotency_key": "sentinel"}))
        responses: dict[tuple[str, str], str] = {}
        for name, arguments in calls:
            try:
                text = _text(await mcp.call_tool(name, arguments))
            except Exception as error:  # noqa: BLE001  pylint: disable=broad-except
                text = f"ERROR {error!r}"
            _assert_no_holdings(text, name)
            responses[(name, json.dumps(arguments, sort_keys=True))] = text

    if profile != "portfolio-ops":
        assert not names & CACHE_JOB_TOOLS
        return
    # Not vacuous: the job tools ran and returned the fixture runs' status.
    assert names >= CACHE_JOB_TOOLS
    for rid in runs.values():
        text = responses[("cache_jobs_run", json.dumps({"run_id": rid}))]
        assert rid in text and not text.startswith("ERROR"), text
    finished = responses[
        ("cache_jobs_run", json.dumps({"run_id": runs["position_history"]}))
    ]
    assert "succeeded_with_warnings" in finished and "STALE" in finished
    assert (
        "RuntimeError"
        in responses[("cache_jobs_run", json.dumps({"run_id": runs["failed"]}))]
    )
    for name, rid in (
        ("cache_jobs_trigger_position_history", runs["position_history"]),
        ("cache_jobs_trigger_etf_holdings", runs["etf_holdings"]),
    ):
        key = json.dumps({"idempotency_key": "sentinel", "params": {}})
        assert rid in responses[(name, key)], name
