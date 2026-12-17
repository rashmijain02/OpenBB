"""``_send`` re-derives the canonical request before signing (#1547 review).

A hand-built :class:`PreparedRequest` must not be able to smuggle a body,
query value or path past validation. ``_send`` rebuilds the request with
``prepare`` (plus the forced read-only portal body) and refuses anything that
is not exactly equal. Every denial asserts nothing reached the transport.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,protected-access

from __future__ import annotations

import dataclasses

import pytest
from portfolio_utils.snaptrade import (
    ALLOWLIST,
    OperationDenied,
    PreparedRequest,
    prepare,
)

from .adapter_support import ACCOUNT_ID, AUTH_ID, make_client, ok_json

ALL_CAPS = {"orders", "portal_session"}
PORTAL = "create_read_only_portal_session"
GET_OPS = sorted(op_id for op_id, op in ALLOWLIST.items() if op.method == "GET")


def _path_params(op_id: str) -> dict[str, str]:
    ids = {"accountId": ACCOUNT_ID, "authorizationId": AUTH_ID}
    return {name: ids[name] for name in ALLOWLIST[op_id].path_params}


def _assert_denied(request: PreparedRequest) -> None:
    client, transport = make_client(capabilities=ALL_CAPS)
    with pytest.raises(OperationDenied):
        client._send(request)
    assert transport.calls == []


def test_forged_portal_trade_body_is_refused() -> None:
    _assert_denied(
        PreparedRequest(
            PORTAL, "POST", "/snapTrade/login", (), {"connectionType": "trade"}
        )
    )


def test_forged_get_with_a_body_is_refused() -> None:
    _assert_denied(PreparedRequest("list_accounts", "GET", "/accounts", (), {"x": "y"}))


@pytest.mark.parametrize("body", [{}, {"x": "y"}, {"connectionType": "read"}])
@pytest.mark.parametrize("op_id", GET_OPS)
def test_every_get_op_refuses_any_body(op_id: str, body: dict[str, str]) -> None:
    legit = prepare(op_id, _path_params(op_id))
    _assert_denied(dataclasses.replace(legit, body=body))


@pytest.mark.parametrize(
    "query",
    [
        (("limit", "5000"),),
        (("limit", "05"),),
        (("startDate", "2026-13-01"),),
        (("type", "BUY; DROP"),),
        (("limit", "5"), ("limit", "6")),
        (("evil", "1"),),
        (("clientId", "x"),),
    ],
)
def test_forged_query_value_is_refused(query: tuple[tuple[str, str], ...]) -> None:
    path = f"/accounts/{ACCOUNT_ID}/transactions"
    _assert_denied(PreparedRequest("get_transactions", "GET", path, query))


@pytest.mark.parametrize(
    "body",
    [
        {"connectionType": "read", "evil": "1"},
        {"connectionType": "read", "broker": "bad broker"},
        {},
        None,
    ],
)
def test_forged_portal_body_variants_are_refused(body: dict[str, str] | None) -> None:
    _assert_denied(PreparedRequest(PORTAL, "POST", "/snapTrade/login", (), body))


@pytest.mark.parametrize(
    "path",
    [
        f"/accounts/{ACCOUNT_ID}/positions/all",  # path of another op
        "/accounts/not-a-uuid/holdings",
    ],
)
def test_forged_path_is_refused(path: str) -> None:
    _assert_denied(PreparedRequest("get_holdings", "GET", path, ()))


def test_forged_method_on_a_legit_path_is_refused() -> None:
    _assert_denied(PreparedRequest("list_accounts", "POST", "/accounts", ()))


@pytest.mark.parametrize("bad", ["not a request", None, ("list_accounts", "GET")])
def test_non_prepared_request_objects_are_refused(bad: object) -> None:
    _assert_denied(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("op_id", GET_OPS)
def test_canonical_get_requests_still_send(op_id: str) -> None:
    client, transport = make_client(capabilities=ALL_CAPS)
    client._send(prepare(op_id, _path_params(op_id)))
    assert len(transport.calls) == 1 and transport.calls[0]["body"] is None


def test_canonical_paged_query_still_sends() -> None:
    client, transport = make_client()
    client.get_transactions(ACCOUNT_ID, start_date="2026-01-01", offset=0, limit=4)
    assert "limit=4" in transport.calls[0]["url"]


def test_portal_call_still_sends_read_only_body() -> None:
    client, transport = make_client(capabilities={"portal_session"})
    transport.responses.append(ok_json({"redirectURI": "https://example.invalid/x"}))
    client.create_read_only_portal_session(broker="FIDELITY")
    assert b'"connectionType":"read"' in transport.calls[0]["body"].replace(b" ", b"")
