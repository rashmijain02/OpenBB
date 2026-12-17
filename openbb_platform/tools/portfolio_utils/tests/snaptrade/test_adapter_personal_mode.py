"""Personal API key mode only (D1, AT-02, FR-002/FR-003)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import json

import pytest
from portfolio_utils.snaptrade import (
    InvalidRequestParameter,
    PersonalApiKey,
    PortalSession,
)

from .adapter_support import CANARY_CLIENT_ID, make_client, ok_json

PORTAL_URL = "https://app.snaptrade.com/snapTrade/redeemToken?token=SYNTH-PORTAL"


def test_credentials_have_no_user_registration_fields() -> None:
    with pytest.raises(TypeError):
        PersonalApiKey(  # type: ignore[call-arg]  # pylint: disable=unexpected-keyword-arg
            client_id="c", consumer_key="k", user_secret="s"  # noqa: S106
        )
    with pytest.raises(TypeError):
        PersonalApiKey(  # type: ignore[call-arg]  # pylint: disable=unexpected-keyword-arg
            client_id="c", consumer_key="k", user_id="u"
        )


@pytest.mark.parametrize("client_id,key", [("", "k"), ("c", ""), (None, "k")])
def test_credentials_must_be_present(client_id: object, key: object) -> None:
    with pytest.raises(ValueError):
        PersonalApiKey(client_id=client_id, consumer_key=key)  # type: ignore[arg-type]


def test_portal_session_always_requests_read_only() -> None:
    transport_resp = ok_json({"redirectURI": PORTAL_URL, "sessionId": "sess-1"})
    client, transport = make_client(capabilities={"portal_session"})
    transport.responses.append(transport_resp)
    session = client.create_read_only_portal_session()
    (call,) = transport.calls
    assert json.loads(call["body"]) == {"connectionType": "read"}
    assert isinstance(session, PortalSession)
    assert session.reveal_redirect_uri() == PORTAL_URL
    assert session.session_id == "sess-1"


def test_portal_session_supports_reconnect_with_uuid() -> None:
    client, transport = make_client(capabilities={"portal_session"})
    transport.responses.append(ok_json({"redirectURI": PORTAL_URL}))
    client.create_read_only_portal_session(
        reconnect="00000000-0000-4000-8000-000000000101"
    )
    body = json.loads(transport.calls[0]["body"])
    assert body == {
        "connectionType": "read",
        "reconnect": "00000000-0000-4000-8000-000000000101",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"connectionType": "trade"},
        {"connectionType": "trade-if-available"},
        {"connectionType": "READ"},
        {"userId": "u"},
        {"userSecret": "s"},
        {"customRedirect": "https://evil.example"},
        {"reconnect": "not-a-uuid"},
        {"broker": "FID ELITY"},
    ],
)
def test_portal_body_cannot_widen_scope(body: dict[str, str]) -> None:
    client, transport = make_client(capabilities={"portal_session"})
    with pytest.raises(InvalidRequestParameter):
        client.call("create_read_only_portal_session", body=body)
    assert transport.calls == []


def test_portal_session_repr_hides_the_url() -> None:
    session = PortalSession(redirect_uri=PORTAL_URL, session_id="sess-1")
    assert "SYNTH-PORTAL" not in repr(session)
    assert "SYNTH-PORTAL" not in str(session)


def test_portal_response_without_url_is_an_error() -> None:
    client, transport = make_client(capabilities={"portal_session"})
    transport.responses.append(ok_json({"encryptedMessageData": {}}))
    with pytest.raises(Exception) as err:
        client.create_read_only_portal_session()
    assert "SYNTH" not in str(err.value)


def test_get_operations_send_no_body() -> None:
    client, transport = make_client()
    with pytest.raises(InvalidRequestParameter):
        client.call("list_accounts", body={"x": 1})
    assert transport.calls == []


def test_client_id_is_used_only_in_query() -> None:
    client, transport = make_client()
    client.list_brokerages()
    assert CANARY_CLIENT_ID in transport.calls[0]["url"]
    assert CANARY_CLIENT_ID not in json.dumps(transport.calls[0]["headers"])
