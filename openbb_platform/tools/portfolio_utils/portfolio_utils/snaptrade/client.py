"""Worker-only SnapTrade read client, Personal API key mode (#1547).

This is NOT an OpenBB provider. It is used only by worker processes (probe
CLI, sync jobs). Reader and provider packages must never import it (see the
import-boundary test). It can only issue the read operations in
:data:`~portfolio_utils.snaptrade.operations.ALLOWLIST`.

Request lifecycle (``call``)::

    prepare()           allowlist + parameter validation (no secrets yet)
    capability check    orders / portal_session must be enabled explicitly
    _send()
      rederive()        rebuild via prepare (+ forced read-only portal body);
                        the request must equal it exactly (method, path,
                        query, body), so a hand-built PreparedRequest cannot
                        smuggle a body or unvalidated value
      match_request()   re-derive the op from the final URL; must agree
      guards            FS-008 hooks: cost guard, rate limiter (may veto)
      sign + transport  one attempt; no retry here
      status handling   3xx refused, non-2xx -> SnapTradeHTTPError

Extension points for FS-008 (pagination completeness, retry/backoff, rate
limit, cost guard): pass ``guards`` (callables receiving the
:class:`PreparedRequest` before signing; raise an ``OperationDenied`` to veto),
wrap the injected ``transport``, and drive paging from ``call`` /
:class:`ReadResult` (``rate_limit`` carries the ``X-RateLimit-*`` and
``Retry-After`` headers; :class:`SnapTradeHTTPError` carries ``retry_after``).

Logs carry operation ids, HTTP status codes and error categories only.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlencode

from .credentials import PersonalApiKey
from .errors import (
    CapabilityDisabled,
    OperationDenied,
    RedirectRefused,
    ResponseDecodeError,
    SnapTradeAdapterError,
    SnapTradeHTTPError,
    TransportError,
)
from .headers import parse_retry_after
from .operations import (
    CAPABILITIES,
    OFFICIAL_BASE_URL,
    PreparedRequest,
    get_operation,
    match_request,
    prepare,
    rederive,
)
from .signing import compute_signature, encode_body
from .transport import Transport, TransportResponse, UrllibTransport

logger = logging.getLogger("portfolio_utils.snaptrade")

Guard = Callable[[PreparedRequest], None]
_RATE_HEADERS = ("retry-after", "x-ratelimit-")


@dataclass(frozen=True)
class ReadResult:
    """Decoded response of one read. ``repr`` never shows the payload."""

    op_id: str
    status: int
    data: Any = field(repr=False)
    rate_limit: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __str__(self) -> str:
        """Return the same payload-free text as ``repr``."""
        return repr(self)


class PortalSession:
    """Read-only Connection Portal session. The URL is a bearer secret."""

    __slots__ = ("_redirect_uri", "session_id")

    def __init__(self, redirect_uri: str, session_id: str | None = None) -> None:
        """Hold the portal URL privately."""
        self._redirect_uri = redirect_uri
        self.session_id = session_id

    def reveal_redirect_uri(self) -> str:
        """Return the portal URL, for handing to the owner's browser only."""
        return self._redirect_uri

    def __repr__(self) -> str:
        """Return a repr without the URL."""
        return "PortalSession(redirect_uri=<redacted>)"

    __str__ = __repr__


class SnapTradeReadClient:
    """Signed, allowlisted, read-only SnapTrade client (Personal API key)."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        credentials: PersonalApiKey,
        *,
        transport: Transport | None = None,
        clock: Callable[[], int] | None = None,
        capabilities: Iterable[str] = (),
        guards: Sequence[Guard] = (),
        timeout: float = 30.0,
    ) -> None:
        """Create a client. There is no base-URL override by design."""
        if not isinstance(credentials, PersonalApiKey):
            raise TypeError("credentials must be a PersonalApiKey")
        enabled = frozenset(capabilities)
        if not enabled <= CAPABILITIES:
            raise ValueError("unknown capability requested")
        self._credentials = credentials
        self._transport: Transport = transport or UrllibTransport()
        self._clock = clock or (lambda: int(time.time()))
        self._capabilities = enabled
        self._guards = tuple(guards)
        self._timeout = float(timeout)

    def __repr__(self) -> str:
        """Return a repr without credentials or request state."""
        return (
            "SnapTradeReadClient(mode='personal', "
            f"capabilities={sorted(self._capabilities)})"
        )

    __str__ = __repr__

    # -- generic seam ------------------------------------------------------

    def call(
        self,
        op_id: str,
        path_params: Mapping[str, Any] | None = None,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> ReadResult:
        """Run one allowlisted operation by id; everything else is rejected."""
        try:
            prepared = prepare(op_id, path_params, query, body)
            if prepared.op_id == "create_read_only_portal_session":
                prepared = _force_read_only(prepared)
        except OperationDenied as exc:
            logger.warning("snaptrade request denied category=%s", exc.category)
            raise
        return self._send(prepared)

    def _send(self, prepared: PreparedRequest) -> ReadResult:
        try:
            prepared = _canonical(prepared)
        except OperationDenied as exc:
            logger.warning("snaptrade request denied category=%s", exc.category)
            raise
        client_id = self._credentials.client_id
        query = (
            ("clientId", client_id),
            ("timestamp", str(int(self._clock()))),
            *prepared.query,
        )
        query_string = urlencode(query, quote_via=quote, safe="")
        url = f"{OFFICIAL_BASE_URL}{prepared.path}?{query_string}"
        try:
            op = match_request(prepared.method, url)
            if op.op_id != get_operation(prepared.op_id).op_id:
                raise OperationDenied("request does not match its operation")
            if op.capability and op.capability not in self._capabilities:
                raise CapabilityDisabled("operation capability is not enabled")
            for guard in self._guards:
                guard(prepared)
        except OperationDenied as exc:
            logger.warning("snaptrade request denied category=%s", exc.category)
            raise
        body = encode_body(prepared.body) if prepared.body is not None else None
        headers = {
            "Accept": "application/json",
            "Signature": compute_signature(
                prepared.path,
                query_string,
                prepared.body,
                self._credentials.consumer_key(),
            ),
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        response = self._transmit(prepared.method, url, headers, body)
        return self._decode(op.op_id, response)

    def _transmit(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> TransportResponse:
        own_error: SnapTradeAdapterError | None = None
        response: TransportResponse | None = None
        try:
            response = self._transport.send(method, url, headers, body, self._timeout)
        except SnapTradeAdapterError as exc:  # messages are fixed and safe
            own_error = exc
        except Exception:  # pylint: disable=broad-exception-caught
            response = None
        if own_error is not None:
            logger.warning("snaptrade transport error category=%s", own_error.category)
            raise own_error from None
        if not isinstance(response, TransportResponse):
            logger.warning("snaptrade transport error category=transport")
            raise TransportError("snaptrade transport failure") from None
        return response

    def _decode(self, op_id: str, response: TransportResponse) -> ReadResult:
        status = response.status
        headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
        logger.info("snaptrade op=%s status=%s", op_id, status)
        if 300 <= status < 400:
            raise RedirectRefused("snaptrade redirect refused")
        if not 200 <= status < 300:
            raise SnapTradeHTTPError(
                status, _retry_after(headers, float(self._clock()))
            )
        data: Any = None
        decoded = True
        try:
            data = json.loads(response.body.decode("utf-8"), parse_float=Decimal)
        except (ValueError, UnicodeDecodeError):
            decoded = False
        if not decoded:
            logger.warning("snaptrade op=%s category=decode", op_id)
            raise ResponseDecodeError("snaptrade response is not valid JSON")
        rate = {k: v for k, v in headers.items() if k.startswith(_RATE_HEADERS)}
        return ReadResult(op_id, status, data, rate)

    # -- named read operations --------------------------------------------

    def list_accounts(self) -> ReadResult:
        """``GET /accounts``."""
        return self.call("list_accounts")

    def get_account_details(self, account_id: str) -> ReadResult:
        """``GET /accounts/{accountId}/details``."""
        return self.call("get_account_details", {"accountId": account_id})

    def get_holdings(self, account_id: str) -> ReadResult:
        """``GET /accounts/{accountId}/holdings`` (deprecated upstream)."""
        return self.call("get_holdings", {"accountId": account_id})

    def get_positions(self, account_id: str) -> ReadResult:
        """``GET /accounts/{accountId}/positions/all`` (includes tax lots)."""
        return self.call("get_positions", {"accountId": account_id})

    def get_balances(self, account_id: str) -> ReadResult:
        """``GET /accounts/{accountId}/balances/v2``."""
        return self.call("get_balances", {"accountId": account_id})

    def get_transactions(  # pylint: disable=too-many-arguments
        self,
        account_id: str,
        *,
        start_date: Any = None,
        end_date: Any = None,
        transaction_type: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
    ) -> ReadResult:
        """``GET /accounts/{accountId}/transactions`` (one page)."""
        return self.call(
            "get_transactions",
            {"accountId": account_id},
            _txn_query(start_date, end_date, transaction_type, offset, limit),
        )

    def get_activities(  # pylint: disable=too-many-arguments
        self,
        account_id: str,
        *,
        start_date: Any = None,
        end_date: Any = None,
        transaction_type: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
    ) -> ReadResult:
        """``GET /accounts/{accountId}/activities`` (deprecated; one page)."""
        return self.call(
            "get_activities",
            {"accountId": account_id},
            _txn_query(start_date, end_date, transaction_type, offset, limit),
        )

    def get_orders_all(
        self, account_id: str, *, state: str | None = None, days: int | None = None
    ) -> ReadResult:
        """``GET /accounts/{accountId}/orders/all``; needs the orders capability."""
        query = {k: v for k, v in (("state", state), ("days", days)) if v is not None}
        return self.call("get_orders_all", {"accountId": account_id}, query)

    def list_connections(self) -> ReadResult:
        """``GET /authorizations`` (connection status)."""
        return self.call("list_connections")

    def get_connection(self, authorization_id: str) -> ReadResult:
        """``GET /authorizations/{authorizationId}``."""
        return self.call("get_connection", {"authorizationId": authorization_id})

    def list_brokerages(self) -> ReadResult:
        """``GET /brokerages`` (reference data)."""
        return self.call("list_brokerages")

    def list_exchanges(self) -> ReadResult:
        """``GET /exchanges`` (reference data)."""
        return self.call("list_exchanges")

    def create_read_only_portal_session(
        self, *, broker: str | None = None, reconnect: str | None = None
    ) -> PortalSession:
        """``POST /snapTrade/login`` with ``connectionType=read``.

        Owner-triggered control only (needs the ``portal_session``
        capability); never call it from a scheduled job.
        """
        body = {k: v for k, v in (("broker", broker), ("reconnect", reconnect)) if v}
        result = self.call("create_read_only_portal_session", body=body)
        data = result.data if isinstance(result.data, dict) else {}
        url = data.get("redirectURI")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ResponseDecodeError("portal response has no redirect URI")
        session_id = data.get("sessionId")
        return PortalSession(url, session_id if isinstance(session_id, str) else None)


def _canonical(request: PreparedRequest) -> PreparedRequest:
    """Return the canonical request, or raise if ``request`` differs from it.

    Last choke point before signing: re-derive the request with ``prepare``
    (plus the forced read-only portal body) and require exact equality of
    method, path, query and body.
    """
    canonical = rederive(request)
    if canonical.op_id == "create_read_only_portal_session":
        canonical = _force_read_only(canonical)
    body = request.body
    if (
        request.op_id != canonical.op_id
        or request.method != canonical.method
        or request.path != canonical.path
        or request.query != canonical.query
        or (None if body is None else dict(body)) != canonical.body
    ):
        raise OperationDenied("request does not match its canonical form")
    return canonical


def _force_read_only(prepared: PreparedRequest) -> PreparedRequest:
    body = dict(prepared.body or {})
    if body.get("connectionType", "read") != "read":  # pragma: no cover
        raise OperationDenied("portal sessions are read-only")
    body["connectionType"] = "read"
    return PreparedRequest(
        prepared.op_id, prepared.method, prepared.path, prepared.query, body
    )


def _txn_query(
    start_date: Any,
    end_date: Any,
    transaction_type: str | None,
    offset: int | None,
    limit: int | None,
) -> dict[str, Any]:
    pairs = (
        ("startDate", start_date),
        ("endDate", end_date),
        ("type", transaction_type),
        ("offset", offset),
        ("limit", limit),
    )
    return {k: v for k, v in pairs if v is not None}


def _retry_after(headers: Mapping[str, str], now: float) -> int | None:
    return parse_retry_after(headers.get("retry-after"), now)
