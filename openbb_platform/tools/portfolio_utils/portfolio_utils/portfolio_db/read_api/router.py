"""HTTP routes of the canonical read API: ``GET /api/v1/portfolio/...`` (#1560).

Follows the ``/api/v1`` pattern of ``openbb_core.api`` (``APIRouter`` with a
resource prefix, mounted under ``/api/v{version}``) in its own small FastAPI
app, like the import wizard: it is **not** mounted into the OpenBB platform
API, so the MCP server never inventories it and no AI tool can call it.

* Read-only: only ``GET`` routes exist; no sync, refresh or live flag. A
  ``live``/``refresh``/``provider`` query parameter is rejected (PRD 13.6).
* Token gated: ``Authorization: Bearer`` must match ``PDP_READ_API_TOKEN_FILE``
  (file wins) or ``PDP_READ_API_TOKEN``; unset fails closed with 503.
* Owner scoped: the token is bound to one owner, ``PDP_READ_API_OWNER_ID``
  (D1: single owner). The owner is never taken from the request.
* Every response, errors included, is the envelope, carries
  ``privacy_classification=private_no_model`` and ``Cache-Control: no-store``.

Routes::

    GET /api/v1/portfolio/accounts
    GET /api/v1/portfolio/accounts/{account_id}
    GET /api/v1/portfolio/accounts/{account_id}/{positions|balances|activities|orders}
    GET /api/v1/portfolio/positions/history

Query parameters of a resource read: ``cursor``, ``limit``, ``as_of`` (an
instant; on activities the business cut, see ``service``), ``as_known_at``
(activities only: the knowledge cut, #1684), ``start_date`` / ``end_date``
(activities only). Future cuts on activities are refused.

``positions/history`` (#1770) is the owner's canonical positions-history
series, the same as the widget reader's (#1729): one point per generation day,
rolled-away (#1659) and erased (#1658) generations left out. It takes no
query parameter and is not paged (at most one point per generation day).
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from .errors import (
    InvalidRequest,
    NotConfigured,
    ReadApiError,
    Unauthorized,
    Unavailable,
)
from .repository import PortfolioReadRepository
from .service import DEFAULT_LIMIT, ReadService, error_envelope
from .settings import ReaderConfigError, ReaderSettings

LOG = logging.getLogger(__name__)

API_PREFIX = "/api/v1"  # openbb_core api_settings.prefix for version 1
TOKEN_ENV = "PDP_READ_API_TOKEN"  # noqa: S105  # nosec B105
TOKEN_FILE_ENV = "PDP_READ_API_TOKEN_FILE"  # noqa: S105  # nosec B105
OWNER_ENV = "PDP_READ_API_OWNER_ID"
BYPASS_PARAMS = frozenset({"live", "refresh", "provider", "source", "upstream"})
RETRY_AFTER_S = "30"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
}


def configured_token() -> str:
    """Return the bearer token (file wins, read per request), or ``""``."""
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", TOKEN_FILE_ENV)
            return ""
    return os.environ.get(TOKEN_ENV, "").strip()


def authorize(request: Request) -> str:
    """Check the bearer token and return the owner id it is bound to."""
    expected = configured_token()
    if not expected:
        raise NotConfigured()
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        supplied.strip().encode(), expected.encode()
    ):
        raise Unauthorized()
    owner = os.environ.get(OWNER_ENV, "").strip().lower()
    if not _UUID.fullmatch(owner):
        raise NotConfigured()
    return owner


def _response(body: dict[str, Any], status: int = 200) -> JSONResponse:
    headers = dict(_HEADERS)
    if status == 503:
        headers["Retry-After"] = RETRY_AFTER_S
    elif status == 401:  # RFC 9110: name the scheme the caller must use (#1695)
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=status, headers=headers)


def _error(exc: ReadApiError) -> JSONResponse:
    state = "unavailable" if isinstance(exc, Unavailable) else None
    return _response(error_envelope(exc.as_error(), state), exc.status)


def _int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        raise InvalidRequest("limit must be an integer") from None


def _instant(value: str | None, name: str = "as_of") -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise InvalidRequest(f"{name} must be an ISO 8601 timestamp") from None
    if parsed.tzinfo is None:
        raise InvalidRequest(f"{name} must be timezone-qualified")
    return parsed


def _day(value: str | None, name: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise InvalidRequest(f"{name} must be YYYY-MM-DD") from None


def build_router(get_service: Callable[[], ReadService]) -> APIRouter:
    """Return the ``/portfolio`` router; mount it under :data:`API_PREFIX`."""
    router = APIRouter(prefix="/portfolio", tags=["Portfolio"])

    def handle(request: Request, call: Callable[[ReadService, str], dict]):
        try:
            owner = authorize(request)
            bypass = BYPASS_PARAMS.intersection(request.query_params.keys())
            if bypass:
                raise InvalidRequest("upstream/live reads are not available here")
            return _response(call(get_service(), owner))
        except ReadApiError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            # Never a bare 500: keep the envelope, privacy label and no-store.
            LOG.error("portfolio read API internal error (%s)", type(exc).__name__)
            return _error(ReadApiError())

    @router.get("/accounts")
    def accounts(request: Request) -> JSONResponse:
        q = request.query_params
        return handle(
            request,
            lambda svc, owner: svc.list_accounts(
                owner,
                cursor=q.get("cursor"),
                limit=_int(q.get("limit"), DEFAULT_LIMIT),
            ),
        )

    @router.get("/accounts/{account_id}")
    def account(account_id: str, request: Request) -> JSONResponse:
        return handle(request, lambda svc, owner: svc.get_account(owner, account_id))

    @router.get("/positions/history")
    def positions_history(request: Request) -> JSONResponse:
        return handle(request, lambda svc, owner: svc.positions_history(owner))

    @router.get("/accounts/{account_id}/{resource}")
    def account_resource(account_id: str, resource: str, request: Request):
        q = request.query_params
        return handle(
            request,
            lambda svc, owner: svc.read_resource(
                owner,
                account_id,
                resource,
                cursor=q.get("cursor"),
                limit=_int(q.get("limit"), DEFAULT_LIMIT),
                as_of=_instant(q.get("as_of")),
                as_known_at=_instant(q.get("as_known_at"), "as_known_at"),
                start_date=_day(q.get("start_date"), "start_date"),
                end_date=_day(q.get("end_date"), "end_date"),
            ),
        )

    return router


def default_service() -> ReadService:
    """Build the reader from ``PDP_PORTFOLIO_DB_*`` (raises NotConfigured)."""
    try:
        cfg = ReaderSettings.from_env()
    except ReaderConfigError as exc:
        LOG.warning("portfolio read API not configured: %s", exc)
        raise NotConfigured() from None
    return ReadService(PortfolioReadRepository(cfg.connect, cfg.database))


def create_app(service: ReadService | None = None) -> FastAPI:
    """Standalone app serving :func:`build_router` under ``/api/v1``."""
    app = FastAPI(
        title="OpenBB portfolio read API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    cached: list[ReadService] = [service] if service is not None else []

    def get_service() -> ReadService:
        if not cached:
            cached.append(default_service())
        return cached[0]

    app.include_router(build_router(get_service), prefix=API_PREFIX)
    return app
