"""Canary test: secrets, signed URLs and data never reach logs/reprs/errors.

Uses the FS-006 fixture canaries plus a synthetic secret that appears nowhere
else (FR-039, S17).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import logging
import traceback
from collections.abc import Mapping

import pytest
from portfolio_utils.snaptrade import (
    PersonalApiKey,
    SnapTradeAdapterError,
    TransportResponse,
)

from .adapter_support import (
    ACCOUNT_ID,
    CANARY_CLIENT_ID,
    SYNTHETIC_SECRET,
    RecordingTransport,
    make_client,
    ok_json,
)
from .isolation import (
    CANARY_ACCOUNT_NUMBER,
    CANARY_AMOUNT,
    CANARY_SECRETS,
    CANARY_SYMBOL,
    load_fixture,
)

SECRETS = (*CANARY_SECRETS, SYNTHETIC_SECRET)
DATA_CANARIES = (CANARY_ACCOUNT_NUMBER, CANARY_SYMBOL, CANARY_AMOUNT)


def _assert_clean(text: str) -> None:
    for canary in (*SECRETS, *DATA_CANARIES, "Signature=", "api.snaptrade.com/"):
        assert canary not in text, canary


class ExplodingTransport(RecordingTransport):
    """Raises an exception whose text embeds the full signed request."""

    def send(  # type: ignore[override]
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> TransportResponse:
        """Record, then fail with the signed request in the message."""
        super().send(method, url, headers, body, timeout)
        raise OSError(f"boom {url} {dict(headers)} {SYNTHETIC_SECRET}")


def test_credentials_repr_and_str_are_redacted() -> None:
    creds = PersonalApiKey(client_id=CANARY_CLIENT_ID, consumer_key=SYNTHETIC_SECRET)
    _assert_clean(repr(creds) + str(creds) + format(creds))
    assert "redacted" in repr(creds)


def test_client_repr_is_redacted() -> None:
    client, _ = make_client(consumer_key=SYNTHETIC_SECRET)
    _assert_clean(repr(client) + str(client) + repr(vars(client)))


def test_full_run_logs_nothing_sensitive(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, transport = make_client(consumer_key=SYNTHETIC_SECRET)
    transport.responses.extend(
        [
            ok_json(load_fixture("accounts/accounts_list.json")),
            ok_json(load_fixture("positions/positions_all.json")),
            ok_json(load_fixture("balances_v2/balances_v2.json")),
            ok_json({"detail": CANARY_ACCOUNT_NUMBER}, 401),
        ]
    )
    accounts = client.list_accounts()
    positions = client.get_positions(ACCOUNT_ID)
    balances = client.get_balances(ACCOUNT_ID)
    with pytest.raises(SnapTradeAdapterError):
        client.list_connections()
    assert caplog.records, "the adapter must log operation outcomes"
    _assert_clean("\n".join(r.getMessage() for r in caplog.records))
    _assert_clean(caplog.text)
    for result in (accounts, positions, balances):
        _assert_clean(repr(result) + str(result))


def test_fixture_canaries_really_are_in_the_payload() -> None:
    blob = str(load_fixture("accounts/accounts_list.json"))
    assert CANARY_ACCOUNT_NUMBER in blob  # the canary test is not vacuous


def test_transport_failure_hides_signed_url_and_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = make_client(ExplodingTransport(), consumer_key=SYNTHETIC_SECRET)
    with pytest.raises(SnapTradeAdapterError) as err:
        client.get_positions(ACCOUNT_ID)
    exc = err.value
    assert exc.__cause__ is None and exc.__suppress_context__
    formatted = "".join(traceback.format_exception(exc))
    _assert_clean(str(exc) + repr(exc) + formatted)
    _assert_clean(caplog.text)
    assert exc.category == "transport"


def test_denials_do_not_echo_caller_input(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    client, _ = make_client()
    with pytest.raises(SnapTradeAdapterError) as err:
        client.call(SYNTHETIC_SECRET)
    _assert_clean(str(err.value) + caplog.text)
    with pytest.raises(SnapTradeAdapterError) as err:
        client.call("get_positions", path_params={"accountId": CANARY_ACCOUNT_NUMBER})
    _assert_clean(str(err.value) + caplog.text)
    with pytest.raises(SnapTradeAdapterError) as err:
        client.call(
            "get_transactions",
            path_params={"accountId": ACCOUNT_ID},
            query={"type": SYNTHETIC_SECRET},
        )
    _assert_clean(str(err.value) + caplog.text)
