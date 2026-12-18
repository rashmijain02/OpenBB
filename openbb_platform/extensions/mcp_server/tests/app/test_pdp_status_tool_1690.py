"""PDP status-only MCP tool (#1690).

Owner rule (#1689): MCP gets status only. These tests pin the output schema
(no fact fields), the policy registration (admitted to the Portfolio profiles
only, traceable to its work family) and the fail-closed behaviour when the
portfolio database is not configured. Synthetic values only; no database.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

import json
import re

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from openbb_mcp_server.adapters import pdp_status as adapter
from openbb_mcp_server.app.app import create_mcp_server
from openbb_mcp_server.models.settings import MCPSettings
from openbb_mcp_server.service.exposure_policy import ExposurePolicy
from portfolio_utils.portfolio_db import freshness
from portfolio_utils.portfolio_db.read_api import status as pdp_status

PATH = "/api/v1/pdp/status"
CREDENTIALS = ("synthetic-user", "x" * 32)
OWNER = "00000000-0000-4000-8000-000000000001"
CANARY = "CANARY-7c1e"
# A property name that names a fact: amounts and values, symbols, quantities,
# account or owner identifiers, labels, institutions, free text descriptions.
FACT_FIELD = re.compile(
    r"amount|price|value|units|quantity|quantities|qty|symbol|ticker|cusip|isin|cost|"
    r"balance_|market|weight|account_id|account_ref|account_number|owner|"
    r"label|institution|description|holding|position_|^id$|_id$",
    re.IGNORECASE,
)
_ENV_PREFIXES = ("PDP_PORTFOLIO_DB_", "PDP_READ_API_")


@pytest.fixture(autouse=True)
def _no_pdp_settings(monkeypatch):
    """Keep the PDP database unconfigured in every test."""
    for name in list(__import__("os").environ):
        if name.startswith(_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)


def _property_names(schema) -> set[str]:
    """Every property name anywhere in a JSON schema (``$defs`` included)."""
    found: set[str] = set()
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "properties" and isinstance(value, dict):
                found |= set(value)
            found |= _property_names(value)
    elif isinstance(schema, list):
        for item in schema:
            found |= _property_names(item)
    return found


def _settings(profile):
    return MCPSettings(
        api_prefix="/api/v1",
        capability_profile=profile,
        default_tool_categories=["all"],
        default_skills_dir=None,
    )


def _text(result) -> str:
    parts = [str(result)]
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        parts.append(json.dumps(structured, default=str))
    for item in getattr(result, "content", None) or []:
        parts.append(str(getattr(item, "text", item)))
    return "\n".join(parts)


def _available_summary(**overrides):
    out = pdp_status.empty_status(pdp_status.AVAILABLE)
    out.update(
        configured=True,
        connection_state="ready",
        blocked=False,
        blocked_reason=None,
        policy_epoch=4,
        consent_state="active",
        pending_approvals=0,
        freshness="warn",
        last_successful_retrieval_at="2026-12-16T00:00:00Z",
        last_publication_at="2026-12-16T00:00:00Z",
        rolled_back=False,
        erasure_fence="none",
        erased_bindings=0,
        coverage=[
            {
                "resource": "positions",
                "accounts": 2,
                "cache_states": {"hit": 1, "stale": 1, "verified-empty": 0, "miss": 0},
                "completeness": {
                    "complete": 2,
                    "complete_empty": 0,
                    "partial": 0,
                    "legacy_unverified": 0,
                    "not_recorded": 0,
                },
                "freshness": "warn",
                "rolled_back": False,
            }
        ],
        warnings=[{"code": "stale", "message": "no newer accepted generation"}],
    )
    out.update(overrides)
    return out


# -- schema contract ----------------------------------------------------------


def test_output_schema_contains_no_fact_fields():
    """Contract: no property of the tool's output schema names a fact."""
    names = _property_names(adapter.PdpStatus.model_json_schema(by_alias=True))
    assert {"connection_state", "freshness", "coverage", "consent_state"} <= names
    assert sorted(n for n in names if FACT_FIELD.search(n)) == []


def test_published_route_schema_is_the_status_model():
    """The OpenAPI response the MCP tool is built from uses the same model."""
    app = adapter.compose_pdp_status_app(FastAPI())
    schema = app.openapi()
    response = schema["paths"][PATH]["get"]["responses"]["200"]["content"]
    ref = response["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    assert ref == "PdpStatus"
    names = _property_names(schema["components"]["schemas"])
    assert sorted(n for n in names if FACT_FIELD.search(n)) == []


def test_model_forbids_extra_keys_and_free_text():
    """A fact smuggled into the summary is refused, not passed through."""
    with pytest.raises(ValueError):
        adapter.PdpStatus.model_validate(_available_summary(owner_id=OWNER))
    with pytest.raises(ValueError):
        adapter.PdpStatus.model_validate(_available_summary(blocked_reason=CANARY))


def test_vocabulary_is_shared_with_freshness_rule_and_read_api():
    schema = adapter.PdpStatus.model_json_schema(by_alias=True)
    defs = schema["$defs"]
    cov = defs["PdpResourceCoverage"]["properties"]
    assert tuple(cov["freshness"]["enum"]) == freshness.STATES
    states = defs["PdpCacheStates"]["properties"]
    assert set(states) == {"hit", "stale", "verified-empty", "miss"}


def test_invalid_summary_fails_closed_to_unavailable():
    """A summary that does not validate never reaches the client."""
    out = adapter.build_pdp_status(lambda: _available_summary(owner_id=OWNER))
    assert out.availability == "unavailable"
    assert OWNER not in out.model_dump_json()


def test_route_returns_summary_with_read_api_alias():
    app = adapter.compose_pdp_status_app(FastAPI())
    body = TestClient(app).get(PATH).json()
    assert body["availability"] == "not_configured"
    body = adapter.build_pdp_status(_available_summary).model_dump(by_alias=True)
    assert body["coverage"][0]["cache_states"]["verified-empty"] == 0


# -- policy and traceability ----------------------------------------------------


def test_router_members_match_reviewed_policy_group():
    names = {
        str((r.openapi_extra or {}).get("mcp_config", {}).get("name"))
        for r in adapter.router.routes
        if isinstance(r, APIRoute)
    }
    policy = ExposurePolicy.load()
    reviewed = policy.document.traceability.reviewed_capability_members
    assert names == set(reviewed["platform-pdp-status"].members) == {"pdp_status"}


@pytest.mark.parametrize(
    ("profile", "admitted"),
    [("portfolio-read", True), ("portfolio-ops", True), ("platform-standard", False)],
)
def test_policy_admits_status_tool_to_portfolio_profiles_only(profile, admitted):
    policy = ExposurePolicy.load()
    assert policy.is_operation_admitted("GET", PATH, profile) is admitted
    decision = policy.classify_path("GET", PATH)
    assert decision.rule_id == "pdp-status-only"
    owners = policy.document.traceability.rule_owners
    assert owners[decision.rule_id] == "pdp-status-mcp"


# -- MCP runtime ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["portfolio-read", "portfolio-ops"])
async def test_tool_is_listed_and_fails_closed_without_database(profile):
    mcp = create_mcp_server(_settings(profile), FastAPI(), auth=CREDENTIALS)
    names = {tool.name for tool in await mcp.list_tools()}
    assert "pdp_status" in names
    text = _text(await mcp.call_tool("pdp_status", {}))
    assert "not_configured" in text
    assert "Traceback" not in text and "Error" not in text


@pytest.mark.asyncio
async def test_unreachable_database_is_unavailable_without_detail(monkeypatch):
    monkeypatch.setenv("PDP_PORTFOLIO_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_PORT", "1")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_USER", "nobody")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_PASSWORD", CANARY)
    monkeypatch.setenv("PDP_PORTFOLIO_DB_NAME", "openbb_portfolio")
    monkeypatch.setenv("PDP_PORTFOLIO_DB_TLS", "disabled")
    monkeypatch.setenv("PDP_READ_API_OWNER_ID", OWNER)

    def refused(*_args, **_kwargs):
        raise OSError(f"cannot reach 127.0.0.1:1 password={CANARY}")

    monkeypatch.setattr(
        pdp_status.ReaderSettings, "connect", lambda self: refused(), raising=True
    )
    mcp = create_mcp_server(_settings("portfolio-read"), FastAPI(), auth=CREDENTIALS)
    text = _text(await mcp.call_tool("pdp_status", {}))
    assert "unavailable" in text
    assert CANARY not in text and OWNER not in text


@pytest.mark.asyncio
async def test_available_summary_round_trips_through_mcp(monkeypatch):
    monkeypatch.setattr(pdp_status, "read_status", _available_summary)
    monkeypatch.setattr(
        adapter.build_pdp_status, "__defaults__", (_available_summary,), raising=True
    )
    mcp = create_mcp_server(_settings("portfolio-read"), FastAPI(), auth=CREDENTIALS)
    text = _text(await mcp.call_tool("pdp_status", {}))
    assert '"connection_state": "ready"' in text or "ready" in text
    assert "verified-empty" in text


@pytest.mark.asyncio
async def test_standard_profile_has_no_status_tool():
    mcp = create_mcp_server(_settings("platform-standard"), FastAPI())
    names = {tool.name for tool in await mcp.list_tools()}
    assert "pdp_status" not in names
