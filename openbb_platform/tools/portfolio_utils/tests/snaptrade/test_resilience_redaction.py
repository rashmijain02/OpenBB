"""FS-006 canaries through the FS-008 layers (#1548, FR-039, S17).

Secrets, account numbers, symbols and amounts never reach logs, reprs or
exceptions raised by the cost guard, retry, rate-limit or pagination code.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import logging
import traceback

import pytest
from portfolio_utils.snaptrade import SnapTradeAdapterError
from portfolio_utils.snaptrade.pagination import fetch_snapshot, fetch_transactions

from .adapter_support import ACCOUNT_ID, SYNTHETIC_SECRET, make_client
from .isolation import (
    CANARY_ACCOUNT_NUMBER,
    CANARY_AMOUNT,
    CANARY_SECRETS,
    CANARY_SYMBOL,
)
from .resilience_support import fixture_response, make_reader, page_responses, status

FORBIDDEN = (
    *CANARY_SECRETS,
    SYNTHETIC_SECRET,
    CANARY_ACCOUNT_NUMBER,
    CANARY_SYMBOL,
    CANARY_AMOUNT,
    "Signature=",
    "api.snaptrade.com",
    "consumer",
)


def _assert_clean(text: str) -> None:
    for canary in FORBIDDEN:
        assert canary not in text, canary


def test_full_read_cycle_logs_are_clean(caplog):
    responses = [
        *page_responses(),
        fixture_response("positions/positions_all.json"),
        fixture_response("balances_v2/balances_v2.json"),
    ]
    reader, _, _ = make_reader(responses)
    with caplog.at_level(logging.DEBUG):
        txns = fetch_transactions(
            reader, ACCOUNT_ID, page_size=4, connection_is_disabled=False
        )
        pos = fetch_snapshot(
            reader, "get_positions", ACCOUNT_ID, connection_is_disabled=False
        )
        bal = fetch_snapshot(
            reader, "get_balances", ACCOUNT_ID, connection_is_disabled=False
        )
    assert txns.is_complete and pos.is_complete and bal.is_complete
    _assert_clean("\n".join(r.getMessage() for r in caplog.records))
    for env in (txns, pos, bal):
        _assert_clean(repr(env) + str(env) + repr(env.coverage))


def test_positions_fixture_really_contains_a_data_canary():
    # Guards the test above against a fixture that has no canary at all.
    body = fixture_response("positions/positions_all.json").body.decode()
    assert any(c in body for c in (CANARY_SYMBOL, CANARY_AMOUNT, CANARY_ACCOUNT_NUMBER))


@pytest.mark.parametrize("code", [429, 500, 503])
def test_retry_exhaustion_exception_is_clean(code, caplog):
    reader, _, _ = make_reader([status(code, **{"Retry-After": "1"})] * 5)
    with caplog.at_level(logging.DEBUG), pytest.raises(SnapTradeAdapterError) as info:
        reader.read("get_balances", {"accountId": ACCOUNT_ID})
    exc = info.value
    assert exc.__cause__ is None and exc.__suppress_context__
    _assert_clean(str(exc) + repr(exc))
    _assert_clean("".join(traceback.format_exception(exc)))
    _assert_clean("\n".join(r.getMessage() for r in caplog.records))
    assert ACCOUNT_ID not in str(exc)


def test_secret_in_transport_exception_never_surfaces(caplog):
    class Leaky:
        def send(self, method, url, headers, body, timeout):  # noqa: D102
            raise TimeoutError(f"{url} {headers} {SYNTHETIC_SECRET}")

    from portfolio_utils.snaptrade import PersonalApiKey
    from portfolio_utils.snaptrade.retry import build_reader

    from .adapter_support import CANARY_CLIENT_ID, CANARY_CONSUMER_KEY
    from .resilience_support import FakeClock

    clock = FakeClock()
    reader = build_reader(
        PersonalApiKey(client_id=CANARY_CLIENT_ID, consumer_key=CANARY_CONSUMER_KEY),
        transport=Leaky(),
        clock=clock,
        sleep=clock.sleep,
        rng=lambda: 0.0,
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(SnapTradeAdapterError) as info:
        reader.read("list_accounts")
    _assert_clean("".join(traceback.format_exception(info.value)))
    _assert_clean("\n".join(r.getMessage() for r in caplog.records))


def test_reader_repr_is_clean():
    reader, _, _ = make_reader()
    _assert_clean(repr(reader) + str(reader))
    client, _ = make_client()
    _assert_clean(repr(client))
