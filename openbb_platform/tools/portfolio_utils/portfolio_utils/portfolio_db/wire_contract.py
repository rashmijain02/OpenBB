"""One wire contract for the portfolio data platform surfaces (#1695).

The parity audit (#1687, section 3) found the read API, the import-wizard
routes, the operator CLIs and MCP ``pdp_status`` disagreeing on the error
shape, the status code for a bad token, the timestamp format and the names of
the same fields. This module holds the single choice for each, so every
surface imports it instead of keeping its own copy:

* **Error object** ``{code, message, retryable}``: the read API carries it in
  ``errors[]`` of its envelope; the import wizard returns it as the body (plus
  ``detail`` for one release, deprecated). CLIs print ``{"refused": code}``
  (exit 2) or ``{"error": code}`` (exit 1) with the same codes.
* **Status codes** (:data:`STATUS_CODES`): a missing or wrong bearer token is
  401 ``unauthorized``; 403 ``forbidden`` is only for an authenticated caller
  without the owner session or CSRF proof; every 503 carries ``Retry-After``.
* **Instants**: RFC 3339 UTC with ``Z`` (:func:`instant`), never ``+00:00``.
* **Field names**: :data:`LAST_RETRIEVAL` and :data:`LAST_PUBLICATION`; the
  older spellings in :data:`DEPRECATED_ALIASES` are still emitted next to the
  new name for one release.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

RETRY_AFTER_S = "30"
INSTANT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
ERROR_KEYS = frozenset({"code", "message", "retryable"})

# Default ``code`` per HTTP status; a route may send a more specific one.
STATUS_CODES: dict[int, str] = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "too_large",
    422: "validation_failed",
    500: "internal",
    503: "unavailable",
}
# 503 ``not_configured`` is not retryable (an operator must act); 503
# ``unavailable`` is. Both carry ``Retry-After``, as on the read API.
RETRYABLE_CODES = frozenset({"unavailable", "generation_changed"})

LAST_RETRIEVAL = "last_successful_retrieval_at"
LAST_PUBLICATION = "last_publication_at"
# Deprecated spelling -> canonical name. Emitted alongside for one release.
DEPRECATED_ALIASES: dict[str, str] = {
    "last_successful_publication_at": LAST_PUBLICATION,  # import-wizard panel
    "last_success_at": LAST_RETRIEVAL,  # mirror read API sync-status summary
}
VERIFIED_EMPTY = "verified-empty"


def instant(value: datetime | None) -> str | None:
    """Return ``value`` as RFC 3339 UTC with ``Z``; naive values are UTC."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"


def parse_instant(value: Any) -> datetime | None:
    """Parse an ISO 8601 instant (``Z`` or offset; naive is UTC), else ``None``."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def error_object(
    status: int, message: str, code: str | None = None
) -> dict[str, object]:
    """Return the ``{code, message, retryable}`` error object for ``status``."""
    if not code:
        code = STATUS_CODES.get(status, "internal" if status >= 500 else "error")
        if status == 503 and "not configured" in message.lower():
            code = "not_configured"
    return {"code": code, "message": message, "retryable": code in RETRYABLE_CODES}


def error_headers(status: int) -> dict[str, str]:
    """Headers every error of ``status`` carries (``Retry-After`` on 503)."""
    return {"Retry-After": RETRY_AFTER_S} if status == 503 else {}
