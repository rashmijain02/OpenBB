"""Request signing for Personal API key mode (#1547, AT-02, S17).

Golden vectors were produced OFFLINE by calling
``snaptrade_client.request_after_hook.compute_request_signature`` from the
pinned ``snaptrade-python-sdk`` 13.4.18 wheel (hash-checked) with the synthetic
canary consumer key. The adapter re-implements the scheme without importing
the SDK, so these vectors are the independent check.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlsplit

from portfolio_utils.snaptrade import compute_signature

from .adapter_support import (
    ACCOUNT_ID,
    CANARY_CLIENT_ID,
    CANARY_CONSUMER_KEY,
    FROZEN_TS,
    make_client,
    ok_json,
)

QS = f"clientId={CANARY_CLIENT_ID}&timestamp={FROZEN_TS}"


def test_signature_matches_pinned_sdk_vector_get_without_body() -> None:
    sig = compute_signature("/accounts", QS, None, CANARY_CONSUMER_KEY)
    assert sig == "4K33c5XZO9IbAPJB9dZ7gpnAJ1GcysK/FlrYWOtUgCg="


def test_signature_matches_pinned_sdk_vector_with_query() -> None:
    sig = compute_signature(
        f"/accounts/{ACCOUNT_ID}/transactions",
        QS + "&start_date=2026-01-01&offset=0&limit=4",
        None,
        CANARY_CONSUMER_KEY,
    )
    assert sig == "LcPRKhOxP/jS1H0DRt3sfwaHK18iRW6YWlUKCXK8XLY="


def test_signature_matches_pinned_sdk_vector_with_body() -> None:
    sig = compute_signature(
        "/snapTrade/login",
        QS,
        {"connectionType": "read", "broker": "FIDELITY"},
        CANARY_CONSUMER_KEY,
    )
    assert sig == "GGjAGcVltXveR0l24AWfAdA0Dgg42SfVE2sF2T+9YsY="


def test_empty_body_signs_like_no_body() -> None:
    assert compute_signature("/accounts", QS, {}, "k") == compute_signature(
        "/accounts", QS, None, "k"
    )


def test_client_signs_exactly_what_it_sends() -> None:
    client, transport = make_client()
    client.get_transactions(ACCOUNT_ID, start_date="2026-01-01", limit=4)
    (call,) = transport.calls
    parts = urlsplit(call["url"])
    assert parts.scheme == "https" and parts.netloc == "api.snaptrade.com"
    expected = compute_signature(parts.path, parts.query, None, CANARY_CONSUMER_KEY)
    assert call["headers"]["Signature"] == expected
    query = dict(parse_qsl(parts.query))
    assert query["clientId"] == CANARY_CLIENT_ID
    assert query["timestamp"] == str(FROZEN_TS)
    assert query["startDate"] == "2026-01-01"
    assert call["method"] == "GET" and call["body"] is None


def test_consumer_key_is_never_transmitted() -> None:
    client, transport = make_client()
    client.list_accounts()
    (call,) = transport.calls
    blob = call["url"] + json.dumps(call["headers"]) + str(call["body"])
    assert CANARY_CONSUMER_KEY not in blob


def test_personal_mode_sends_no_user_id_or_secret() -> None:
    client, transport = make_client()
    client.list_accounts()
    client.get_positions(ACCOUNT_ID)
    for call in transport.calls:
        query = dict(parse_qsl(urlsplit(call["url"]).query))
        assert "userId" not in query and "userSecret" not in query
        assert set(call["headers"]) >= {"Signature"}
        assert "Authorization" not in call["headers"]


def test_post_body_is_signed_and_sent_identically() -> None:
    client, transport = make_client(capabilities={"portal_session"})
    transport.responses.append(ok_json({"redirectURI": "https://app.example/x"}))
    client.create_read_only_portal_session(broker="FIDELITY")
    (call,) = transport.calls
    parts = urlsplit(call["url"])
    sent = json.loads(call["body"])
    assert sent == {"connectionType": "read", "broker": "FIDELITY"}
    assert call["headers"]["Signature"] == compute_signature(
        parts.path, parts.query, sent, CANARY_CONSUMER_KEY
    )
    assert call["headers"]["Content-Type"] == "application/json"
