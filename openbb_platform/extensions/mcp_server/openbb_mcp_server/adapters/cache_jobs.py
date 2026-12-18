"""Authenticated durable cache-job MCP adapter.

Both allowlisted jobs are portfolio-scoped: their handlers read the held
symbols from ``Portfolio_Positions``. A durable ``JobRun`` therefore carries
held tickers (warnings such as ``"AAPL: <error>"``, ``params.symbols``) and
holdings-derived counts (``requested_symbols``, ``portfolio_etf_count``) in
its result. Owner rule (#1689): MCP shows status, coverage and freshness only.
Every run this adapter returns is projected onto :class:`CacheJobRunStatus`,
which keeps lifecycle state, timestamps, the error class, a warning flag and
the readiness data status, and drops parameters, warning text, warning
counts, error messages and result summaries. The core ``/api/v1/jobs`` API is
unchanged; operators read the full run there or in the worker logs.
"""

import copy
import re
from datetime import datetime
from typing import Annotated, Any, Literal, get_args

from fastapi import APIRouter, Depends, FastAPI, HTTPException, status
from openbb_core.api.dependency.jobs import get_authenticated_job_service
from openbb_core.app.jobs.models import JobRun, JobRunStatus, JobSource
from openbb_core.app.jobs.registry import UnknownJobDefinitionError
from openbb_core.app.service.job_service import JobDefinitionView, JobHealth, JobService
from portfolio_utils.jobs import EtfHoldingsJobParams, PositionHistoryJobParams
from pydantic import BaseModel, Field, ValidationError

_ALLOWED_JOBS = {
    "portfolio.position_history",
    "portfolio.etf_holdings",
}

# Tokens copied from a run result are admitted only from the explicit sets the
# two allowlisted handlers produce (#1700). A pattern such as
# ``^[A-Z][A-Z0-9_]*$`` would also admit a bare held ticker.
# ``outcome``: ``portfolio_utils.jobs`` (lock busy). ``data_status``: the
# readiness aggregate ``portfolio_utils.fmp_sync.checks.DATA_STATUSES``.
CacheJobOutcome = Literal["SKIPPED_BUSY"]
CacheJobDataStatus = Literal[
    "BLOCKED", "CRITICAL", "UNKNOWN", "UNVALIDATED", "WARN", "VALIDATED"
]
_OUTCOMES = frozenset(get_args(CacheJobOutcome))
_DATA_STATUSES = frozenset(get_args(CacheJobDataStatus))
_ERROR_CLASS = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,127}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class CacheJobRunStatus(BaseModel):
    """Status-only view of a portfolio-scoped cache-job run (#1689).

    No held symbol, parameter, warning text, error message or
    holdings-derived count is present. Warnings are reported as a flag only:
    their number would reveal how many held symbols failed (#1700).
    """

    run_id: str
    job_name: str
    handler_version: int
    source: JobSource
    status: JobRunStatus
    attempt: int
    max_attempts: int
    scheduled_for: datetime | None = None
    available_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error_type: str | None = Field(
        default=None, description="Exception class name of a failed run."
    )
    has_warnings: bool = Field(
        default=False,
        description="Whether the run recorded warnings; count and text are withheld.",
    )
    outcome: CacheJobOutcome | None = Field(
        default=None, description="Handler outcome token, e.g. SKIPPED_BUSY."
    )
    data_status: CacheJobDataStatus | None = Field(
        default=None, description="Price readiness data status after the run."
    )
    target_date: str | None = Field(
        default=None, description="Market session the readiness check evaluated."
    )


def _token(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _member(value: Any, allowed: frozenset[str]) -> Any:
    """Return ``value`` only when it is one of the explicit enum values."""
    return value if isinstance(value, str) and value in allowed else None


def _status_view(run: JobRun) -> CacheJobRunStatus:
    """Project a durable run onto the MCP status-only view."""
    summary = run.result.summary if run.result else {}
    readiness = summary.get("readiness")
    readiness = readiness if isinstance(readiness, dict) else {}
    return CacheJobRunStatus(
        run_id=run.run_id,
        job_name=run.job_name,
        handler_version=run.handler_version,
        source=run.source,
        status=run.status,
        attempt=run.attempt,
        max_attempts=run.max_attempts,
        scheduled_for=run.scheduled_for,
        available_at=run.available_at,
        created_at=run.created_at,
        updated_at=run.updated_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        error_type=(
            (_token(run.error_type, _ERROR_CLASS) or "Error")
            if run.error_type
            else None
        ),
        has_warnings=bool(run.result and run.result.warnings),
        outcome=_member(summary.get("outcome"), _OUTCOMES),
        data_status=_member(readiness.get("data_status"), _DATA_STATUSES),
        target_date=_token(readiness.get("target_date"), _ISO_DATE),
    )


class PositionHistoryTrigger(BaseModel):
    """Typed manual position-history request."""

    params: PositionHistoryJobParams = Field(default_factory=PositionHistoryJobParams)
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )


class EtfHoldingsTrigger(BaseModel):
    """Typed manual ETF-holdings request."""

    params: EtfHoldingsJobParams = Field(default_factory=EtfHoldingsJobParams)
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )


router = APIRouter(prefix="/api/v1/cache/jobs", tags=["cache", "jobs"])


@router.get(
    "/definitions",
    operation_id="cache_jobs_definitions",
    openapi_extra={"mcp_config": {"name": "cache_jobs_definitions"}},
)
async def definitions(
    service: Annotated[JobService, Depends(get_authenticated_job_service)],
) -> list[JobDefinitionView]:
    """List only the two approved cache warmer definitions."""
    return [
        definition
        for definition in service.list_definitions()
        if definition.name in _ALLOWED_JOBS
    ]


@router.get(
    "/health",
    operation_id="cache_jobs_health",
    openapi_extra={"mcp_config": {"name": "cache_jobs_health"}},
)
async def health(
    service: Annotated[JobService, Depends(get_authenticated_job_service)],
) -> JobHealth:
    """Return durable queue and worker health."""
    return service.health()


@router.get(
    "/runs/{run_id}",
    operation_id="cache_jobs_run",
    openapi_extra={"mcp_config": {"name": "cache_jobs_run"}},
)
async def run_status(
    run_id: str,
    service: Annotated[JobService, Depends(get_authenticated_job_service)],
) -> CacheJobRunStatus:
    """Return the status of one durable run; no symbols or result text."""
    try:
        run = service.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job run not found") from exc
    if run.job_name not in _ALLOWED_JOBS:
        raise HTTPException(status_code=404, detail="Job run not found")
    return _status_view(run)


def _enqueue(
    service: JobService,
    name: str,
    params: BaseModel,
    idempotency_key: str | None,
) -> CacheJobRunStatus:
    dedupe_key = f"mcp:{name}:{idempotency_key}" if idempotency_key else None
    try:
        run = service.enqueue(
            name,
            params.model_dump(mode="json"),
            idempotency_key=dedupe_key,
        )
    except UnknownJobDefinitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Approved job worker definition is unavailable",
        ) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    if run.job_name != name or run.job_name not in _ALLOWED_JOBS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency key belongs to a different job",
        )
    # A reused idempotency key returns an existing, possibly finished run.
    return _status_view(run)


@router.post(
    "/portfolio.position_history/trigger",
    operation_id="cache_jobs_trigger_position_history",
    openapi_extra={"mcp_config": {"name": "cache_jobs_trigger_position_history"}},
    status_code=202,
)
async def trigger_position_history(
    request: PositionHistoryTrigger,
    service: Annotated[JobService, Depends(get_authenticated_job_service)],
) -> CacheJobRunStatus:
    """Durably enqueue a position-history cache warmer run."""
    return _enqueue(
        service,
        "portfolio.position_history",
        request.params,
        request.idempotency_key,
    )


@router.post(
    "/portfolio.etf_holdings/trigger",
    operation_id="cache_jobs_trigger_etf_holdings",
    openapi_extra={"mcp_config": {"name": "cache_jobs_trigger_etf_holdings"}},
    status_code=202,
)
async def trigger_etf_holdings(
    request: EtfHoldingsTrigger,
    service: Annotated[JobService, Depends(get_authenticated_job_service)],
) -> CacheJobRunStatus:
    """Durably enqueue an ETF-holdings cache warmer run."""
    return _enqueue(
        service,
        "portfolio.etf_holdings",
        request.params,
        request.idempotency_key,
    )


def compose_cache_jobs_app(source_app: FastAPI) -> FastAPI:
    """Add allowlisted job controls to an isolated application."""
    composed = copy.copy(source_app)
    composed.router = copy.copy(source_app.router)
    composed.router.middleware_stack = composed.router.app
    composed.middleware_stack = None
    composed.router.routes = list(source_app.router.routes)
    composed.include_router(router)
    composed.openapi_schema = None
    return composed
