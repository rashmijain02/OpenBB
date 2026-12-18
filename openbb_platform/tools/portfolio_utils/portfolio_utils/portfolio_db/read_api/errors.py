"""Structured errors of the canonical read API (#1560, FS-019).

Messages are fixed strings: they never carry identifiers, amounts, SQL, hosts
or driver text, so an error body or log line cannot leak financial data or
reveal whether another owner's account exists.
"""

from __future__ import annotations


class ReadApiError(Exception):
    """Base error: HTTP ``status``, stable ``code``, ``retryable`` hint."""

    status = 500
    code = "internal"
    retryable = False
    default_message = "internal error"

    def __init__(self, message: str | None = None) -> None:
        """Use the class's fixed message unless a safe one is given."""
        super().__init__(message or self.default_message)

    def as_error(self) -> dict[str, object]:
        """Return the ``errors[]`` entry of the envelope."""
        return {"code": self.code, "message": str(self), "retryable": self.retryable}


class NotFound(ReadApiError):
    """Unknown, foreign or malformed id: one answer for all (no existence leak)."""

    status = 404
    code = "not_found"
    default_message = "not found"


class InvalidRequest(ReadApiError):
    """A query parameter is malformed or not allowed for the resource."""

    status = 400
    code = "invalid_request"
    default_message = "invalid request"


class InvalidCursor(ReadApiError):
    """The cursor is malformed or belongs to another scope."""

    status = 400
    code = "invalid_cursor"
    default_message = "invalid cursor; restart pagination without a cursor"


class GenerationChanged(ReadApiError):
    """The generation a cursor is pinned to is no longer the one in force."""

    status = 409
    code = "generation_changed"
    retryable = True
    default_message = (
        "the published generation changed during pagination; "
        "restart without a cursor"
    )


class HistoryUnavailable(ReadApiError):
    """The in-force history cannot prove an as-known-at answer (#1653 3.2).

    Request scoped: no data and no partial page. Triggers: a surviving
    generation of the chain without an interval, a picked revision without a
    recorded lifecycle, or a revision gap that erasure history cannot explain.
    """

    status = 409
    code = "history_unavailable"
    default_message = "as-known-at history is not complete for this cut"


class Unauthorized(ReadApiError):
    """Missing or wrong bearer token."""

    status = 401
    code = "unauthorized"
    default_message = "authorized connection required"


class NotConfigured(ReadApiError):
    """Token, owner or database settings are missing (fails closed)."""

    status = 503
    code = "not_configured"
    default_message = "read API is not configured"


class Unavailable(ReadApiError):
    """The canonical store cannot be read. Never an empty success."""

    status = 503
    code = "unavailable"
    retryable = True
    default_message = "portfolio store unavailable; retry later"
