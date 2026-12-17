"""Operation allowlist: everything else is rejected before the network (AT-03).

Every seam is exercised: the named client methods, the generic ``call`` by
operation id, request preparation, the final pre-send URL check, and the
default transport. Each denial asserts the injected transport recorded zero
calls; the autouse socket block would also raise on any real connection.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,protected-access

from __future__ import annotations

import re

import pytest
from portfolio_utils.snaptrade import (
    ALLOWLIST,
    BillableOperationDenied,
    CapabilityDisabled,
    InvalidRequestParameter,
    OperationDenied,
    OperationNotAllowlisted,
    PreparedRequest,
    TradeOperationDenied,
    UrllibTransport,
    match_request,
)

from .adapter_support import ACCOUNT_ID, AUTH_ID, make_client
from .openapi_support import load_spec

READ_OPS = {
    "list_accounts": ("GET", "/accounts"),
    "get_account_details": ("GET", "/accounts/{accountId}/details"),
    "get_holdings": ("GET", "/accounts/{accountId}/holdings"),
    "get_positions": ("GET", "/accounts/{accountId}/positions/all"),
    "get_balances": ("GET", "/accounts/{accountId}/balances/v2"),
    "get_transactions": ("GET", "/accounts/{accountId}/transactions"),
    "get_activities": ("GET", "/accounts/{accountId}/activities"),
    "get_orders_all": ("GET", "/accounts/{accountId}/orders/all"),
    "list_connections": ("GET", "/authorizations"),
    "get_connection": ("GET", "/authorizations/{authorizationId}"),
    "list_brokerages": ("GET", "/brokerages"),
    "list_exchanges": ("GET", "/exchanges"),
    "create_read_only_portal_session": ("POST", "/snapTrade/login"),
}

TRADE_WORDS = re.compile(
    r"trade|trading|cancel|replace|place|withdraw|transfer|impact|crypto|"
    r"quotes|disable|delete|register|reset|subscriptions",
    re.I,
)
BILLABLE = {
    ("GET", "/accounts/{accountId}/orders/recent"),
    ("GET", "/accounts/{accountId}/recentOrders"),
    ("GET", "/accounts/{accountId}/recentOrders/v2"),
    ("POST", "/authorizations/{authorizationId}/refresh"),
    ("POST", "/authorizations/{authorizationId}/transactions/sync"),
}


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "00000000-0000-4000-8000-000000000001", path)


def _spec_operations() -> list[tuple[str, str]]:
    ops = []
    for path, item in load_spec()["paths"].items():
        for method in item:
            if method in {"get", "post", "put", "patch", "delete"}:
                ops.append((method.upper(), path))
    return ops


# --- the allowlist itself ---------------------------------------------------


def test_allowlist_is_exactly_the_reviewed_read_set() -> None:
    assert {op.op_id: (op.method, op.path) for op in ALLOWLIST.values()} == READ_OPS


def test_every_allowlisted_operation_exists_in_the_pinned_spec() -> None:
    spec_ops = set(_spec_operations())
    for op in ALLOWLIST.values():
        assert (op.method, op.path) in spec_ops, op.op_id


def test_only_the_portal_session_is_not_a_get() -> None:
    non_get = {op.op_id for op in ALLOWLIST.values() if op.method != "GET"}
    assert non_get == {"create_read_only_portal_session"}


def test_no_billable_or_trade_operation_is_allowlisted() -> None:
    for op in ALLOWLIST.values():
        assert (op.method, op.path) not in BILLABLE
        assert not TRADE_WORDS.search(op.path.replace("/snapTrade/", "/")), op.path


# --- seam 1: match_request over the whole pinned spec ------------------------


@pytest.mark.parametrize("method,path", _spec_operations())
def test_every_spec_operation_outside_allowlist_is_denied(
    method: str, path: str
) -> None:
    allowed = {(op.method, op.path) for op in ALLOWLIST.values()}
    url = "https://api.snaptrade.com" + _concrete(path)
    if (method, path) in allowed:
        assert match_request(method, url).path == path
        return
    with pytest.raises(OperationDenied):
        match_request(method, url)


@pytest.mark.parametrize("method,path", sorted(BILLABLE))
def test_billable_operations_get_the_billable_category(method: str, path: str) -> None:
    with pytest.raises(BillableOperationDenied):
        match_request(method, "https://api.snaptrade.com" + _concrete(path))


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/trade/place"),
        ("POST", "/trade/impact"),
        ("POST", "/trade/00000000-0000-4000-8000-000000000001"),
        ("POST", "/accounts/{accountId}/trading/simple"),
        ("POST", "/accounts/{accountId}/trading/cancel"),
        ("POST", "/accounts/{accountId}/trading/replace"),
        ("POST", "/accounts/{accountId}/trading/options"),
        ("POST", "/accounts/{accountId}/trading/crypto"),
        ("PUT", "/accounts/{accountId}"),
        ("DELETE", "/connection/{connectionId}"),
        ("POST", "/authorizations/{authorizationId}/disable"),
        ("POST", "/accounts/{accountId}/transfers"),
        ("POST", "/accounts/{accountId}/withdrawals"),
    ],
)
def test_trade_transfer_and_mutations_get_the_trade_category(
    method: str, path: str
) -> None:
    with pytest.raises(TradeOperationDenied):
        match_request(method, "https://api.snaptrade.com" + _concrete(path))


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", "http://api.snaptrade.com/accounts"),
        ("GET", "https://evil.example/accounts"),
        ("GET", "https://api.snaptrade.com.evil.example/accounts"),
        ("GET", "https://user:pw@api.snaptrade.com/accounts"),
        ("GET", "https://api.snaptrade.com:8443/accounts"),
        ("GET", "https://api.snaptrade.com/api/v1/accounts"),
        ("GET", "https://api.snaptrade.com/accounts#frag"),
        ("GET", "https://api.snaptrade.com/accounts/../trade/place"),
        ("GET", "https://api.snaptrade.com/accounts/x%2F..%2Ftrade/positions/all"),
        ("GET", "https://api.snaptrade.com/accounts/not-a-uuid/positions/all"),
        ("GET", "https://api.snaptrade.com/accounts?userSecret=s"),
        ("GET", "https://api.snaptrade.com/accounts?userId=u"),
        ("GET", "https://api.snaptrade.com/accounts?anything=1"),
        ("HEAD", "https://api.snaptrade.com/accounts"),
        ("OPTIONS", "https://api.snaptrade.com/accounts"),
        ("get", "https://api.snaptrade.com/accounts"),
        ("POST", "https://api.snaptrade.com/accounts"),
        ("GET", "https://api.snaptrade.com/snapTrade/registerUser"),
        ("GET", "ftp://api.snaptrade.com/accounts"),
        ("GET", "file:///etc/passwd"),
    ],
)
def test_arbitrary_urls_and_methods_are_denied(method: str, url: str) -> None:
    with pytest.raises(OperationDenied):
        match_request(method, url)


def test_signing_query_params_are_accepted_on_match() -> None:
    url = (
        "https://api.snaptrade.com/accounts/"
        f"{ACCOUNT_ID}/transactions?clientId=c&timestamp=1&startDate=2026-01-01"
    )
    assert match_request("GET", url).op_id == "get_transactions"


# --- seam 2: generic call by operation id -----------------------------------


@pytest.mark.parametrize(
    "op_id",
    [
        "place_order",
        "Trading_placeForceOrder",
        "cancel_order",
        "replace_order",
        "transfer",
        "withdraw",
        "refresh_connection",
        "get_recent_orders",
        "register_user",
        "reset_user_secret",
        "delete_connection",
        "",
        "../trade/place",
    ],
)
def test_call_rejects_unknown_operation_ids_before_network(op_id: str) -> None:
    client, transport = make_client()
    with pytest.raises(OperationNotAllowlisted):
        client.call(op_id)
    assert transport.calls == []


def test_call_runs_an_allowlisted_operation() -> None:
    client, transport = make_client()
    client.call("get_positions", path_params={"accountId": ACCOUNT_ID})
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "params",
    [
        {"accountId": "../../trade/place"},
        {"accountId": "00000000-0000-4000-8000-000000000001/../x"},
        {"accountId": "CANARY-ACCT-0000-9999"},
        {"accountId": ""},
        {},
        {"accountId": ACCOUNT_ID, "extra": "x"},
    ],
)
def test_path_parameters_are_strict_uuids(params: dict[str, str]) -> None:
    client, transport = make_client()
    with pytest.raises(InvalidRequestParameter):
        client.call("get_positions", path_params=params)
    assert transport.calls == []


@pytest.mark.parametrize(
    "query",
    [
        {"userId": "u"},
        {"userSecret": "s"},
        {"clientId": "spoof"},
        {"timestamp": "1"},
        {"startDate": "2026-13-45"},
        {"startDate": "yesterday"},
        {"limit": -1},
        {"limit": "4; DROP"},
        {"offset": True},
        {"type": "BUY&userSecret=x"},
        {"unknown": "x"},
    ],
)
def test_query_parameters_are_allowlisted_and_typed(query: dict[str, object]) -> None:
    client, transport = make_client()
    with pytest.raises(InvalidRequestParameter):
        client.call(
            "get_transactions", path_params={"accountId": ACCOUNT_ID}, query=query
        )
    assert transport.calls == []


@pytest.mark.parametrize("query", [{"state": "cancel"}, {"days": 0}, {"days": 91}])
def test_orders_query_is_bounded(query: dict[str, object]) -> None:
    client, transport = make_client(capabilities={"orders"})
    with pytest.raises(InvalidRequestParameter):
        client.call(
            "get_orders_all", path_params={"accountId": ACCOUNT_ID}, query=query
        )
    assert transport.calls == []


# --- seam 3: capability gating (D6 orders, owner-only portal) ---------------


def test_orders_require_the_orders_capability() -> None:
    client, transport = make_client()
    with pytest.raises(CapabilityDisabled):
        client.get_orders_all(ACCOUNT_ID)
    assert transport.calls == []
    client, transport = make_client(capabilities={"orders"})
    client.get_orders_all(ACCOUNT_ID, state="executed", days=30)
    assert len(transport.calls) == 1


def test_portal_session_requires_the_portal_capability() -> None:
    client, transport = make_client()
    with pytest.raises(CapabilityDisabled):
        client.create_read_only_portal_session()
    assert transport.calls == []


def test_unknown_capabilities_are_rejected() -> None:
    with pytest.raises(ValueError):
        make_client(capabilities={"trading"})


# --- seam 4: the final pre-send check ---------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/trade/place"),
        ("GET", f"/accounts/{ACCOUNT_ID}/orders/recent"),
        ("POST", f"/authorizations/{AUTH_ID}/refresh"),
        ("PUT", f"/accounts/{ACCOUNT_ID}"),
    ],
)
def test_send_rechecks_a_tampered_prepared_request(method: str, path: str) -> None:
    client, transport = make_client()
    forged = PreparedRequest(op_id="get_positions", method=method, path=path, query=())
    with pytest.raises(OperationDenied):
        client._send(forged)
    assert transport.calls == []


def test_guard_hook_runs_before_network_and_can_veto() -> None:
    seen: list[str] = []

    def veto(request: PreparedRequest) -> None:
        seen.append(request.op_id)
        raise BillableOperationDenied("cost guard")

    client, transport = make_client(guards=[veto])
    with pytest.raises(BillableOperationDenied):
        client.list_accounts()
    assert seen == ["list_accounts"] and transport.calls == []


# --- seam 5: the default transport refuses non-allowlisted URLs -------------


@pytest.mark.parametrize(
    "method,url",
    [
        ("POST", "https://api.snaptrade.com/trade/place"),
        ("GET", "https://evil.example/accounts"),
        ("GET", "http://api.snaptrade.com/accounts"),
    ],
)
def test_default_transport_refuses_before_opening_a_socket(
    method: str, url: str
) -> None:
    transport = UrllibTransport()
    opened: list[object] = []
    transport._opener.open = lambda *a, **k: opened.append(a)  # type: ignore[method-assign]
    with pytest.raises(OperationDenied):
        transport.send(method, url, {}, None, 5.0)
    assert opened == []


# --- no trade surface on the client ----------------------------------------


def test_client_exposes_no_trade_or_transfer_methods() -> None:
    client, _ = make_client()
    public = [name for name in dir(client) if not name.startswith("_")]
    bad = re.compile(
        r"trade|trading|order_(place|cancel|replace)|place|cancel|replace|"
        r"withdraw|transfer|refresh|register|user_secret|delete|disable|recent",
        re.I,
    )
    assert not [n for n in public if bad.search(n)]
