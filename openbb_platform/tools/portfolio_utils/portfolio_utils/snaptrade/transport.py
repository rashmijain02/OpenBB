"""HTTP transport for the SnapTrade worker adapter (#1547, FR-047, PRD 15.2).

The default :class:`UrllibTransport` uses only the standard library and is
deliberately narrow:

* HTTPS only, through a single ``HTTPSHandler`` with a verifying TLS context
  (``CERT_REQUIRED``, hostname checks, TLS 1.2+). An unverified context is
  refused.
* No proxy handler (``ProxyHandler({})`` equivalent): proxy environment
  variables are ignored, so the signed URL is never handed to a proxy.
* Redirects are never followed; a 3xx comes back as a response and the client
  rejects it, so a signed URL cannot be replayed to another host.
* No ``http:``, ``file:``, ``ftp:`` or ``data:`` handlers.
* Every request is re-checked against the operation allowlist before the
  opener is used.
* Failures surface as :class:`TransportError` with a fixed message, never the
  underlying exception text (which can embed the URL).

Tests inject their own transport (anything with a matching ``send``).
"""

from __future__ import annotations

import ssl
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from .errors import TransportError
from .operations import match_request

#: Upper bound on a response body (bytes); larger bodies are refused.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class TransportResponse:
    """Raw upstream response handed back to the client."""

    status: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


class Transport(Protocol):  # pylint: disable=too-few-public-methods
    """Anything that can send one already-signed request."""

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> TransportResponse:
        """Send the request once and return the raw response."""


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect; the 3xx falls through as an HTTPError."""

    def redirect_request(  # type: ignore[override]  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, req, fp, code, msg, headers, newurl
    ) -> None:
        return None


def _verified_context(ctx: ssl.SSLContext | None) -> ssl.SSLContext:
    if ctx is None:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise ValueError("SnapTrade transport requires a verifying TLS context")
    ctx.minimum_version = max(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
    return ctx


class UrllibTransport:  # pylint: disable=too-few-public-methods
    """Standard-library HTTPS transport with no proxy and no redirects."""

    def __init__(self, ssl_context: ssl.SSLContext | None = None) -> None:
        """Build the narrow opener; refuse a non-verifying TLS context."""
        self._ssl_context = _verified_context(ssl_context)
        opener = urllib.request.OpenerDirector()
        # No ProxyHandler at all (the ProxyHandler({}) equivalent): unlike
        # build_opener(), nothing here ever reads *_PROXY environment
        # variables, so the signed URL is never sent to a proxy.
        for handler in (
            urllib.request.HTTPSHandler(context=self._ssl_context),
            _RefuseRedirects(),
            urllib.request.HTTPDefaultErrorHandler(),
            urllib.request.HTTPErrorProcessor(),
        ):
            opener.add_handler(handler)
        self._opener = opener

    def __repr__(self) -> str:
        """Return a repr without any request state."""
        return "UrllibTransport(tls=verified, proxy=none, redirects=refused)"

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> TransportResponse:
        """Send one allowlisted request; never follow redirects."""
        match_request(method, url)
        # match_request pinned the scheme to https and the host to the API.
        request = urllib.request.Request(  # noqa: S310
            url, data=body, headers=dict(headers), method=method
        )
        result: TransportResponse | None = None
        # Errors are recorded and raised only after the except blocks, so no
        # lower-level exception (whose text/attrs can hold the signed URL) is
        # ever attached as __context__ or __cause__.
        try:
            with self._opener.open(request, timeout=timeout) as resp:
                result = _response(resp.status, resp.headers, resp)
        except urllib.error.HTTPError as exc:
            try:
                result = _response(exc.code, exc.headers, exc)
            except (OSError, ValueError):
                result = None
            finally:
                exc.close()
        except (OSError, ValueError, ssl.SSLError):
            result = None
        if result is None:
            raise TransportError("snaptrade transport failure") from None
        return result


def _response(status: int, headers, stream) -> TransportResponse | None:  # type: ignore[no-untyped-def]
    data = stream.read(MAX_RESPONSE_BYTES + 1) if stream is not None else b""
    if data is None or len(data) > MAX_RESPONSE_BYTES:
        return None
    return TransportResponse(int(status), dict(headers or {}), bytes(data))
