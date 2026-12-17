"""Read-only operation allowlist and request validation (#1547, AT-03, PRD 14).

Only the operations in :data:`ALLOWLIST` can ever be sent. Each is pinned to
one HTTP method and one path template from the vendored OpenAPI snapshot, with
an explicit set of query parameters and validators. Everything else (trade,
cancel, modify, transfer, withdrawal, disable/delete, user registration,
billable recent-orders and manual refresh/sync, any arbitrary URL or method)
is rejected here, before a request is signed or a socket is opened.

:func:`match_request` re-derives the operation from a final ``(method, url)``
pair. The client calls it immediately before handing a signed request to the
transport, and the default transport calls it again, so a forged or tampered
request object cannot reach the network either.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .errors import (
    BillableOperationDenied,
    InvalidRequestParameter,
    OperationNotAllowlisted,
    TradeOperationDenied,
)

OFFICIAL_HOST = "api.snaptrade.com"
OFFICIAL_BASE_URL = f"https://{OFFICIAL_HOST}"

#: Query parameters added by signing; never accepted from callers.
SIGNING_QUERY_PARAMS = frozenset({"clientId", "timestamp"})
#: Optional capabilities a client may enable (D6 orders; owner-only portal).
CAPABILITIES = frozenset({"orders", "portal_session"})

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(rf"\A{_UUID}\Z")
_BILLABLE_RE = re.compile(
    r"/orders/recent/?$|/recentOrders(/v2)?/?$|/refresh/?$|/transactions/sync/?$",
    re.I,
)
_TRADE_RE = re.compile(
    r"trade|trading|cancel|replace|place|transfer|withdraw|disable|"
    r"/connection/|crypto|impact",
    re.I,
)
_MUTATING_METHODS = frozenset({"PUT", "PATCH", "DELETE"})

Validator = Callable[[Any], str]


def _date(value: Any) -> str:
    if isinstance(value, dt.datetime):
        raise ValueError
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return dt.date.fromisoformat(value).isoformat()
    raise ValueError


def _int_range(low: int, high: int) -> Validator:
    def check(value: Any) -> str:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError
        if not low <= value <= high:
            raise ValueError
        return str(value)

    return check


def _pattern(regex: str) -> Validator:
    compiled = re.compile(rf"\A(?:{regex})\Z")

    def check(value: Any) -> str:
        if not isinstance(value, str) or not compiled.match(value):
            raise ValueError
        return value

    return check


def _choice(*options: str) -> Validator:
    def check(value: Any) -> str:
        if value not in options:
            raise ValueError
        return str(value)

    return check


_TXN_QUERY: Mapping[str, Validator] = MappingProxyType(
    {
        "startDate": _date,
        "endDate": _date,
        "type": _pattern(r"[A-Z_]{1,40}(?:,[A-Z_]{1,40}){0,30}"),
        "offset": _int_range(0, 10**9),
        "limit": _int_range(1, 1000),
    }
)
_PORTAL_BODY: Mapping[str, Validator] = MappingProxyType(
    {
        "connectionType": _choice("read"),
        "broker": _pattern(r"[A-Z0-9_]{1,40}"),
        "reconnect": _pattern(_UUID),
        "connectionPortalVersion": _pattern(r"v\d{1,2}"),
    }
)
_NO_PARAMS: Mapping[str, Validator] = MappingProxyType({})


@dataclass(frozen=True)
class Operation:
    """One allowlisted read operation."""

    op_id: str
    method: str
    path: str
    query: Mapping[str, Validator] = field(default=_NO_PARAMS, repr=False)
    body: Mapping[str, Validator] | None = field(default=None, repr=False)
    capability: str | None = None

    @property
    def path_params(self) -> tuple[str, ...]:
        """Return the template's path parameter names."""
        return tuple(re.findall(r"\{([^}]+)\}", self.path))

    @property
    def path_regex(self) -> re.Pattern[str]:
        """Return a full-match regex for concrete paths of this template."""
        return re.compile(
            r"\A" + re.sub(r"\\\{[^}]+\\\}", _UUID, re.escape(self.path)) + r"\Z"
        )


def _ops(*ops: Operation) -> Mapping[str, Operation]:
    return MappingProxyType({op.op_id: op for op in ops})


#: The complete set of operations the adapter can send. Read-only.
ALLOWLIST: Mapping[str, Operation] = _ops(
    Operation("list_accounts", "GET", "/accounts"),
    Operation("get_account_details", "GET", "/accounts/{accountId}/details"),
    Operation("get_holdings", "GET", "/accounts/{accountId}/holdings"),
    Operation("get_positions", "GET", "/accounts/{accountId}/positions/all"),
    Operation("get_balances", "GET", "/accounts/{accountId}/balances/v2"),
    Operation(
        "get_transactions", "GET", "/accounts/{accountId}/transactions", _TXN_QUERY
    ),
    Operation("get_activities", "GET", "/accounts/{accountId}/activities", _TXN_QUERY),
    Operation(
        "get_orders_all",
        "GET",
        "/accounts/{accountId}/orders/all",
        MappingProxyType(
            {"state": _choice("all", "open", "executed"), "days": _int_range(1, 90)}
        ),
        capability="orders",
    ),
    Operation("list_connections", "GET", "/authorizations"),
    Operation("get_connection", "GET", "/authorizations/{authorizationId}"),
    Operation("list_brokerages", "GET", "/brokerages"),
    Operation("list_exchanges", "GET", "/exchanges"),
    Operation(
        "create_read_only_portal_session",
        "POST",
        "/snapTrade/login",
        body=_PORTAL_BODY,
        capability="portal_session",
    ),
)


@dataclass(frozen=True)
class PreparedRequest:
    """A validated, unsigned request. Holds no credentials."""

    op_id: str
    method: str
    path: str
    query: tuple[tuple[str, str], ...]
    body: Mapping[str, str] | None = None


def get_operation(op_id: Any) -> Operation:
    """Return the allowlisted operation or raise (never echoes the input)."""
    op = ALLOWLIST.get(op_id) if isinstance(op_id, str) else None
    if op is None:
        raise OperationNotAllowlisted("operation is not on the read allowlist")
    return op


def _validated(
    params: Mapping[str, Any], allowed: Mapping[str, Validator], what: str
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, value in params.items():
        validator = allowed.get(key) if isinstance(key, str) else None
        if validator is None:
            raise InvalidRequestParameter(f"{what} parameter is not allowed")
        try:
            out.append((key, validator(value)))
        except (ValueError, TypeError):
            raise InvalidRequestParameter(f"{what} parameter is invalid") from None
    return out


def prepare(
    op_id: str,
    path_params: Mapping[str, Any] | None = None,
    query: Mapping[str, Any] | None = None,
    body: Mapping[str, Any] | None = None,
) -> PreparedRequest:
    """Validate a call against the allowlist and build the unsigned request."""
    op = get_operation(op_id)
    path_params = dict(path_params or {})
    if set(path_params) != set(op.path_params):
        raise InvalidRequestParameter("path parameters do not match the operation")
    path = op.path
    for name, value in path_params.items():
        if not isinstance(value, str) or not _UUID_RE.match(value):
            raise InvalidRequestParameter("path parameter must be a UUID")
        path = path.replace("{" + name + "}", value)
    query_items = _validated(dict(query or {}), op.query, "query")
    prepared_body: dict[str, str] | None = None
    if op.body is None:
        if body:
            raise InvalidRequestParameter("operation takes no request body")
    else:
        prepared_body = dict(_validated(dict(body or {}), op.body, "body"))
    return PreparedRequest(op.op_id, op.method, path, tuple(query_items), prepared_body)


def _wire_param(validator: Validator | None, value: Any) -> Any:
    """Map a validated wire string back to an input ``prepare`` accepts."""
    if validator is None or not isinstance(value, str):
        return value
    try:
        validator(value)
        return value
    except (ValueError, TypeError):
        pass
    if re.fullmatch(r"[1-9][0-9]{0,9}|0", value):
        return int(value)
    return value


def _is_str_pairs(items: Any) -> bool:
    return isinstance(items, tuple) and all(
        isinstance(item, tuple)
        and len(item) == 2
        and all(isinstance(part, str) for part in item)
        for item in items
    )


def rederive(request: Any) -> PreparedRequest:
    """Rebuild ``request`` through :func:`prepare` from its own parameters.

    The result is the canonical request for the same operation, path
    parameters, query and body. Callers compare it with ``request`` for exact
    equality, so a hand-built :class:`PreparedRequest` cannot carry anything
    ``prepare`` would not have produced. Raises an ``OperationDenied``.
    """
    if not isinstance(request, PreparedRequest):
        raise OperationNotAllowlisted("request was not built by prepare")
    op = get_operation(request.op_id)
    path = request.path if isinstance(request.path, str) else ""
    names = op.path_params
    pattern = re.escape(op.path)
    for name in names:
        pattern = pattern.replace(re.escape("{" + name + "}"), f"({_UUID})", 1)
    match = re.fullmatch(pattern, path)
    if request.method != op.method or match is None:
        raise OperationNotAllowlisted("request does not match its operation")
    if not _is_str_pairs(request.query):
        raise InvalidRequestParameter("malformed query parameters")
    keys = [key for key, _ in request.query]
    if len(keys) != len(set(keys)):
        raise InvalidRequestParameter("duplicate query parameter")
    query = {k: _wire_param(op.query.get(k), v) for k, v in request.query}
    body: dict[str, Any] | None = None
    if request.body is not None:
        if op.body is None:
            raise InvalidRequestParameter("operation takes no request body")
        if not isinstance(request.body, Mapping):
            raise InvalidRequestParameter("malformed request body")
        body = {k: _wire_param(op.body.get(k), v) for k, v in request.body.items()}
    return prepare(op.op_id, dict(zip(names, match.groups())), query, body)


def _classify_denial(method: str, path: str) -> None:
    if _BILLABLE_RE.search(path):
        raise BillableOperationDenied("billable operation is blocked (D8)")
    probe = path.replace("/snapTrade/", "/", 1)  # the vendor name is not a verb
    if method in _MUTATING_METHODS or _TRADE_RE.search(probe):
        raise TradeOperationDenied("trade/transfer/mutation is not permitted")
    raise OperationNotAllowlisted("request is not on the read allowlist")


def match_request(method: str, url: str) -> Operation:
    r"""Return the allowlisted operation for a final ``(method, url)`` or raise.

    Enforces https, the exact official host (no userinfo, no port), no
    fragment, a canonical path (no ``..``, ``//``, ``%`` or ``\``), an exact
    template match for the method, and only known query parameter names.
    """
    if not isinstance(method, str) or not isinstance(url, str):
        raise OperationNotAllowlisted("request is not on the read allowlist")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise OperationNotAllowlisted("request is not on the read allowlist") from None
    if (
        parts.scheme != "https"
        or parts.netloc != OFFICIAL_HOST
        or parts.fragment
        or "#" in url
    ):
        raise OperationNotAllowlisted("only the official HTTPS host is allowed")
    path = parts.path
    if not path.startswith("/") or any(s in path for s in ("..", "//", "%", "\\")):
        raise OperationNotAllowlisted("non-canonical request path")
    op = next(
        (
            candidate
            for candidate in ALLOWLIST.values()
            if candidate.method == method and candidate.path_regex.match(path)
        ),
        None,
    )
    if op is None:
        _classify_denial(method.upper(), path)
        raise AssertionError("unreachable")  # pragma: no cover
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=False)
    except ValueError:
        raise InvalidRequestParameter("malformed query string") from None
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        raise InvalidRequestParameter("duplicate query parameter")
    if not set(names) <= SIGNING_QUERY_PARAMS | set(op.query):
        raise InvalidRequestParameter("query parameter is not allowed")
    return op
