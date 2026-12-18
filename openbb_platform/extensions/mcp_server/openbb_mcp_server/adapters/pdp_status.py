"""Status-only portfolio data platform MCP tool (#1690).

Owner rule (#1689): MCP shows status, coverage and freshness only. The single
tool ``pdp_status`` (``GET /api/v1/pdp/status``) reports connector state,
blocked reason, policy epoch, consent state, pending approvals count, freshness
class, last retrieval and publication instants, coverage counts per resource,
the erasure fence and the rolled-back flag, with the read API envelope's
vocabulary (``cache_state`` words, warning codes, the #1691 freshness classes).

It never returns a fact: no amount, symbol, quantity, account or owner
identifier, account label or institution, and no derived analytics. The
response model forbids extra keys and every string is a closed enum, so a
fact field or free text cannot pass through; a summary that does not validate
is replaced by the ``unavailable`` summary instead of an error that might echo
values. The data comes from
:func:`portfolio_utils.portfolio_db.read_api.status.read_status` over the
read-only ``pdp_reader`` settings (``PDP_PORTFOLIO_DB_*``), which fails closed
to ``not_configured`` or ``unavailable`` without exception text.
"""

import copy
from typing import Literal

from fastapi import APIRouter, FastAPI
from portfolio_utils.portfolio_db import freshness
from portfolio_utils.portfolio_db.read_api import status as pdp_status
from pydantic import BaseModel, ConfigDict, Field, ValidationError

Availability = Literal[pdp_status.AVAILABILITY]  # type: ignore[valid-type]
FreshnessClass = Literal[freshness.STATES]  # type: ignore[valid-type]
ConnectionState = Literal[pdp_status.CONNECTION_STATES]  # type: ignore[valid-type]
ConsentState = Literal[pdp_status.CONSENT_STATES]  # type: ignore[valid-type]
ErasureFence = Literal[pdp_status.ERASURE_FENCES]  # type: ignore[valid-type]
Resource = Literal[pdp_status.RESOURCES]  # type: ignore[valid-type]
WarningCode = Literal[pdp_status.WARNING_CODES]  # type: ignore[valid-type]
_STRICT = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class PdpCacheStates(BaseModel):
    """Accounts by read API ``cache_state`` for one resource."""

    model_config = _STRICT

    hit: int = Field(ge=0)
    stale: int = Field(ge=0)
    verified_empty: int = Field(ge=0, alias="verified-empty")
    miss: int = Field(ge=0)


class PdpCompleteness(BaseModel):
    """Effective generations by recorded completeness for one resource."""

    model_config = _STRICT

    complete: int = Field(ge=0)
    complete_empty: int = Field(ge=0)
    partial: int = Field(ge=0)
    legacy_unverified: int = Field(ge=0)
    not_recorded: int = Field(ge=0)


class PdpResourceCoverage(BaseModel):
    """Coverage of one resource across the owner's accounts (counts only)."""

    model_config = _STRICT

    resource: Resource
    accounts: int = Field(ge=0, description="Accounts that can carry the resource.")
    cache_states: PdpCacheStates
    completeness: PdpCompleteness
    freshness: FreshnessClass
    rolled_back: bool


class PdpWarning(BaseModel):
    """A read API envelope warning (fixed code and message)."""

    model_config = _STRICT

    code: WarningCode
    message: str = Field(max_length=120)


class PdpStatus(BaseModel):
    """Status-only summary of the portfolio data platform (no facts)."""

    model_config = _STRICT

    availability: Availability
    provider: Literal["snaptrade"]
    read_only: Literal[True]
    configured: bool | None = None
    connection_state: ConnectionState | None = None
    blocked: bool | None = None
    blocked_reason: str | None = Field(
        default=None, pattern=r"^[a-z_]{1,40}$", description="Gate reason code."
    )
    policy_epoch: int | None = Field(default=None, ge=0)
    consent_state: ConsentState | None = None
    pending_approvals: int | None = Field(default=None, ge=0)
    freshness: FreshnessClass | None = None
    last_successful_retrieval_at: str | None = Field(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z$"
    )
    last_publication_at: str | None = Field(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z$"
    )
    rolled_back: bool | None = None
    erasure_fence: ErasureFence | None = None
    erased_bindings: int | None = Field(default=None, ge=0)
    coverage: list[PdpResourceCoverage] = Field(default_factory=list, max_length=8)
    warnings: list[PdpWarning] = Field(default_factory=list, max_length=8)


def build_pdp_status(read=pdp_status.read_status) -> PdpStatus:
    """Validate the summary; anything unexpected is ``unavailable``."""
    try:
        return PdpStatus.model_validate(read())
    except ValidationError:
        return PdpStatus.model_validate(pdp_status.empty_status(pdp_status.UNAVAILABLE))


router = APIRouter(prefix="/api/v1/pdp", tags=["pdp"])


@router.get(
    "/status",
    operation_id="pdp_status",
    response_model=PdpStatus,
    response_model_by_alias=True,
    openapi_extra={"mcp_config": {"name": "pdp_status", "tags": ["portfolio"]}},
)
def pdp_status_route() -> PdpStatus:
    """Return portfolio data platform status only: no amounts, symbols or ids."""
    return build_pdp_status()


def compose_pdp_status_app(source_app: FastAPI) -> FastAPI:
    """Add the status-only route to an isolated FastAPI application."""
    composed = copy.copy(source_app)
    composed.router = copy.copy(source_app.router)
    composed.router.middleware_stack = composed.router.app
    composed.middleware_stack = None
    composed.router.routes = list(source_app.router.routes)
    composed.include_router(router)
    composed.openapi_schema = None
    return composed
