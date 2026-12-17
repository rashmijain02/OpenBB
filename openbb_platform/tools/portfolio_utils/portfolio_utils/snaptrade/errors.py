"""Adapter errors (#1547).

Every message is a fixed, generic string. No error ever carries a URL, a
query string, a header, a credential, a response body or caller input, and
adapter errors are raised ``from None`` so a lower-level exception (whose text
may embed the signed URL) is never chained into a traceback (FR-039, S17).
"""

from __future__ import annotations


class SnapTradeAdapterError(Exception):
    """Base class. ``category`` is a short, non-sensitive error class."""

    category = "adapter"

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.__class__.__name__)

    def __repr__(self) -> str:
        """Return a repr with the class and category only."""
        return f"{self.__class__.__name__}(category={self.category!r})"


class OperationDenied(SnapTradeAdapterError):
    """The request is outside the read-only allowlist; nothing was sent."""

    category = "denied"


class OperationNotAllowlisted(OperationDenied):
    """Unknown operation, method, host, scheme or path."""

    category = "not_allowlisted"


class TradeOperationDenied(OperationDenied):
    """Trade, cancel, modify, transfer, withdrawal or other mutation."""

    category = "trade_denied"


class BillableOperationDenied(OperationDenied):
    """Billable call (recent orders, manual refresh/sync) blocked under D8."""

    category = "billable_denied"


class CapabilityDisabled(OperationDenied):
    """Allowlisted operation whose capability is not enabled on this client."""

    category = "capability_disabled"


class InvalidRequestParameter(OperationDenied):
    """A path, query or body parameter failed validation."""

    category = "invalid_parameter"


class TransportError(SnapTradeAdapterError):
    """The request could not be completed (network, TLS, timeout)."""

    category = "transport"


class RedirectRefused(TransportError):
    """The upstream answered with a redirect; it is never followed."""

    category = "redirect_refused"


class ResponseDecodeError(SnapTradeAdapterError):
    """The upstream body was not the JSON the operation expects."""

    category = "decode"


class SnapTradeHTTPError(SnapTradeAdapterError):
    """Non-2xx upstream status. Carries status, category and Retry-After only."""

    def __init__(self, status: int, retry_after: int | None = None) -> None:
        self.status = status
        self.retry_after = retry_after
        self.category = http_category(status)
        super().__init__(f"snaptrade http error status={status} ({self.category})")

    def __repr__(self) -> str:
        """Return a repr with status and category only."""
        return f"SnapTradeHTTPError(status={self.status}, category={self.category!r})"


def http_category(status: int) -> str:
    """Map an HTTP status to a generic error category."""
    if status == 401:
        return "auth"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "upstream"
    return "bad_request"
