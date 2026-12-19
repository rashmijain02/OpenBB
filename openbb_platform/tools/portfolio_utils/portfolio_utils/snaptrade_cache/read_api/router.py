"""HTTP routes of the restricted mirror read API: ``/api/v1/broker-cache`` (#1561).

Same posture as the canonical read API (#1560), in its own small FastAPI app
that is **not** mounted into the OpenBB platform API, so the MCP server never
inventories it and no AI tool can call it:

* Read-only ``GET`` metadata routes only; no payload, account, balance,
  position, transaction, order or lot route. A ``live``/``refresh``/
  ``provider``/``payload``/``decrypt`` style parameter is rejected.
* Token gated with its own secret: ``Authorization: Bearer`` must match
  ``PDP_MIRROR_API_TOKEN_FILE`` (file wins) or ``PDP_MIRROR_API_TOKEN``,
  compared in constant time; unset, or equal to the canonical API's
  ``PDP_READ_API_TOKEN[_FILE]``, fails closed with 503.
* Owner scoped: the token is bound to ``PDP_MIRROR_API_OWNER_ID`` and that
  owner's connector binding ``PDP_MIRROR_API_BINDING_ID`` (D1: one owner, one
  binding). Neither is ever taken from the request.
* Account refs are HMAC-SHA-256 under ``PDP_MIRROR_API_REF_KEY_FILE`` (file
  wins) or ``PDP_MIRROR_API_REF_KEY`` (>= 32 bytes); missing fails closed.
* Every response, errors included, is the envelope, carries
  ``privacy_classification=private_no_model`` and ``Cache-Control: no-store``.

Routes::

    GET /api/v1/broker-cache/capabilities
    GET /api/v1/broker-cache/coverage[?resource=...]
    GET /api/v1/broker-cache/sync-status
    GET /api/v1/broker-cache/receipts/{receipt_id}
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ...portfolio_db.read_api.errors import (
    InvalidRequest,
    NotConfigured,
    NotFound,
    ReadApiError,
    Unauthorized,
    Unavailable,
)
from ...portfolio_db.read_api.router import configured_token as canonical_token
from .repository import MirrorReadRepository
from .service import (
    DEFAULT_LIMIT,
    MIN_REF_KEY_BYTES,
    MirrorReadService,
    MirrorScope,
    error_envelope,
)
from .settings import MirrorReaderConfigError, MirrorReaderSettings

LOG = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
TOKEN_ENV = "PDP_MIRROR_API_TOKEN"  # noqa: S105  # nosec B105
TOKEN_FILE_ENV = "PDP_MIRROR_API_TOKEN_FILE"  # noqa: S105  # nosec B105
OWNER_ENV = "PDP_MIRROR_API_OWNER_ID"
BINDING_ENV = "PDP_MIRROR_API_BINDING_ID"
REF_KEY_ENV = "PDP_MIRROR_API_REF_KEY"
REF_KEY_FILE_ENV = "PDP_MIRROR_API_REF_KEY_FILE"
BYPASS_PARAMS = frozenset(
    {
        "live",
        "refresh",
        "provider",
        "source",
        "upstream",
        "payload",
        "payloads",
        "include_payload",
        "raw",
        "decrypt",
    }
)
RETRY_AFTER_S = "30"
NOT_CONFIGURED_MESSAGE = "mirror read API is not configured"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
}


class SharedTokenError(NotConfigured):
    """The mirror token equals the canonical read API token (config error)."""


class MethodNotAllowed(ReadApiError):
    """Only ``GET`` is routed."""

    status = 405
    code = "method_not_allowed"
    default_message = "method not allowed"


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


def configured_ref_key() -> bytes:
    """Return the account-ref HMAC key (file wins, read per request).

    Missing or shorter than :data:`MIN_REF_KEY_BYTES` fails closed. The key is
    never logged or returned.
    """
    path = os.environ.get(REF_KEY_FILE_ENV, "").strip()
    if path:
        try:
            key = Path(path).read_bytes().strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", REF_KEY_FILE_ENV)
            key = b""
    else:
        key = os.environ.get(REF_KEY_ENV, "").strip().encode()
    if len(key) < MIN_REF_KEY_BYTES:
        raise NotConfigured(NOT_CONFIGURED_MESSAGE)
    return key


def _configured_uuid(name: str) -> str:
    value = os.environ.get(name, "").strip().lower()
    if not _UUID.fullmatch(value):
        raise NotConfigured(NOT_CONFIGURED_MESSAGE)
    return value


def authorize(request: Request) -> MirrorScope:
    """Check the bearer token; return the owner and binding it is bound to."""
    expected = configured_token()
    if not expected:
        raise NotConfigured(NOT_CONFIGURED_MESSAGE)
    shared = canonical_token()  # PDP_READ_API_TOKEN[_FILE] of the #1560 API
    if shared and hmac.compare_digest(expected.encode(), shared.encode()):
        # Separate principals: a canonical-API token must never open the mirror.
        LOG.error("mirror read API refused to serve (%s)", SharedTokenError.__name__)
        raise SharedTokenError(NOT_CONFIGURED_MESSAGE)
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        supplied.strip().encode(), expected.encode()
    ):
        raise Unauthorized()
    return MirrorScope(
        _configured_uuid(OWNER_ENV), _configured_uuid(BINDING_ENV), configured_ref_key()
    )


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


def build_router(get_service: Callable[[], MirrorReadService]) -> APIRouter:
    """Return the ``/broker-cache`` router; mount it under :data:`API_PREFIX`."""
    router = APIRouter(prefix="/broker-cache", tags=["Broker cache"])

    def handle(
        request: Request, call: Callable[[MirrorReadService, MirrorScope], dict]
    ):
        try:
            scope = authorize(request)
            if BYPASS_PARAMS.intersection(request.query_params.keys()):
                raise InvalidRequest(
                    "upstream, live or payload reads are not available"
                )
            return _response(call(get_service(), scope))
        except ReadApiError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            # Never a bare 500: keep the envelope, privacy label and no-store.
            LOG.error("mirror read API internal error (%s)", type(exc).__name__)
            return _error(ReadApiError())

    @router.get("/capabilities")
    def capabilities(request: Request) -> JSONResponse:
        q = request.query_params
        return handle(
            request,
            lambda svc, scope: svc.capabilities(
                scope, cursor=q.get("cursor"), limit=_int(q.get("limit"), DEFAULT_LIMIT)
            ),
        )

    @router.get("/coverage")
    def coverage(request: Request) -> JSONResponse:
        q = request.query_params
        return handle(
            request,
            lambda svc, scope: svc.coverage(
                scope,
                resource=q.get("resource"),
                cursor=q.get("cursor"),
                limit=_int(q.get("limit"), DEFAULT_LIMIT),
            ),
        )

    @router.get("/sync-status")
    def sync_status(request: Request) -> JSONResponse:
        q = request.query_params
        return handle(
            request,
            lambda svc, scope: svc.sync_status(
                scope, cursor=q.get("cursor"), limit=_int(q.get("limit"), DEFAULT_LIMIT)
            ),
        )

    @router.get("/receipts/{receipt_id}")
    def receipt(receipt_id: str, request: Request) -> JSONResponse:
        return handle(request, lambda svc, scope: svc.receipt(scope, receipt_id))

    return router


def default_service() -> MirrorReadService:
    """Build the reader from ``PDP_MIRROR_DB_*`` (raises NotConfigured)."""
    try:
        cfg = MirrorReaderSettings.from_env()
    except MirrorReaderConfigError as exc:
        LOG.warning("mirror read API not configured: %s", exc)
        raise NotConfigured(NOT_CONFIGURED_MESSAGE) from None
    return MirrorReadService(MirrorReadRepository(cfg.connect, cfg.database))


def create_app(service: MirrorReadService | None = None) -> FastAPI:
    """Standalone app serving :func:`build_router` under ``/api/v1``."""
    app = FastAPI(
        title="OpenBB restricted source-mirror read API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    cached: list[MirrorReadService] = [service] if service is not None else []

    def get_service() -> MirrorReadService:
        if not cached:
            cached.append(default_service())
        return cached[0]

    app.include_router(build_router(get_service), prefix=API_PREFIX)

    # Framework-generated errors (unknown route, wrong method, bad path) are
    # enveloped and labelled too; the body carries no request detail.
    async def http_error(_request: Request, exc: Exception) -> JSONResponse:
        status = getattr(exc, "status_code", 500)
        if status == 404:
            return _error(NotFound())
        if status == 405:
            return _error(MethodNotAllowed())
        return _error(ReadApiError() if status >= 500 else InvalidRequest())

    async def validation_error(_request: Request, _exc: Exception) -> JSONResponse:
        return _error(InvalidRequest())

    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    return app
