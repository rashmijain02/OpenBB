"""Envelope + pagination completeness (FS-008, #1548, PRD 14).

A partial page set is never reported complete: every anomaly yields an
explicit ``incomplete`` envelope with a reason. Driven by the FS-006
synthetic fixtures through the real adapter, retry and guard stack.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

import copy
import logging
from urllib.parse import parse_qs, urlsplit

import pytest
from portfolio_utils.snaptrade import OperationDenied
from portfolio_utils.snaptrade.cost_guard import CostGuardDenied
from portfolio_utils.snaptrade.envelope import (
    Completeness,
    Coverage,
    Freshness,
    IncompleteReason,
    ReadEnvelope,
    assess_freshness,
    combine,
    connection_disabled,
)
from portfolio_utils.snaptrade.pagination import fetch_snapshot, fetch_transactions

from .adapter_support import ACCOUNT_ID, AUTH_ID, ok_json
from .isolation import load_fixture
from .resilience_support import (
    PAGE_FILES,
    fixture_response,
    make_reader,
    page_responses,
    status,
)

R = IncompleteReason


def _page(relative: str) -> dict:
    return copy.deepcopy(load_fixture(relative))


def _offsets(transport) -> list[int]:
    return [
        int(parse_qs(urlsplit(c["url"]).query)["offset"][0]) for c in transport.calls
    ]


def _fetch(responses, **kwargs):
    reader, transport, clock = make_reader(responses)
    kwargs.setdefault("page_size", 4)
    kwargs.setdefault("connection_is_disabled", False)
    return fetch_transactions(reader, ACCOUNT_ID, **kwargs), transport, clock


# -- happy path -------------------------------------------------------------


def test_three_consistent_pages_are_complete():
    env, transport, _ = _fetch(page_responses())
    assert env.completeness is Completeness.COMPLETE
    assert env.is_complete
    assert env.reasons == ()
    assert env.records == 11 == env.expected_total == len(env.data)
    assert env.pages == 3
    assert _offsets(transport) == [0, 4, 8]
    assert env.coverage.fetched == (f"get_transactions:{ACCOUNT_ID}",)
    assert env.coverage.missing == ()


def test_empty_initial_sync_is_complete_with_zero_records():
    env, transport, _ = _fetch(
        [fixture_response("transactions/transactions_empty_initial_sync.json")]
    )
    assert env.is_complete
    assert env.records == 0 and env.data == []
    assert len(transport.calls) == 1


def test_transient_error_mid_pagination_is_retried_and_still_complete():
    pages = page_responses()
    env, transport, _ = _fetch([pages[0], status(503), pages[1], pages[2]])
    assert env.is_complete
    assert env.attempts == 4
    assert _offsets(transport) == [0, 4, 4, 8]


# -- incomplete detection ---------------------------------------------------


def test_truncated_page_set_is_incomplete():
    # Server stops after page 2: page 3 request fails permanently.
    pages = page_responses()
    env, _, _ = _fetch([pages[0], pages[1], status(500), status(500), status(500)])
    assert env.completeness is Completeness.INCOMPLETE
    assert R.FETCH_FAILED in env.reasons
    assert env.records == 8 and env.expected_total == 11
    assert env.error_category == "upstream"
    assert env.coverage.failed == (f"get_transactions:{ACCOUNT_ID}",)


def test_missing_page_detected_when_server_skips_ahead():
    env, _, _ = _fetch(
        [page_responses()[0], fixture_response("transactions/transactions_page_3.json")]
    )
    assert not env.is_complete
    assert env.reasons == (R.MISSING_PAGE,)
    assert env.records == 4


def test_cursor_loop_detected_when_server_repeats_a_page():
    first = page_responses()[0]
    env, transport, _ = _fetch([first, page_responses()[0]])
    assert env.reasons == (R.CURSOR_LOOP,)
    assert len(transport.calls) == 2


def test_total_changed_between_pages_is_incomplete():
    env, _, _ = _fetch(
        [
            page_responses()[0],
            fixture_response("transactions/transactions_page_2_shifted.json"),
        ]
    )
    assert env.reasons == (R.TOTAL_MISMATCH,)
    assert env.records == 4


def test_short_middle_page_is_page_size_anomaly():
    short = _page("transactions/transactions_page_2.json")
    short["data"] = short["data"][:3]
    env, _, _ = _fetch([page_responses()[0], ok_json(short)])
    assert env.reasons == (R.PAGE_SIZE_ANOMALY,)
    assert not env.is_complete


def test_oversized_page_is_page_size_anomaly():
    big = _page("transactions/transactions_page_1.json")
    big["data"] = big["data"] + big["data"][:1]
    env, _, _ = _fetch([ok_json(big)])
    assert env.reasons == (R.PAGE_SIZE_ANOMALY,)


def test_empty_page_before_total_is_page_size_anomaly():
    empty = _page("transactions/transactions_page_2.json")
    empty["data"] = []
    env, transport, _ = _fetch([page_responses()[0], ok_json(empty)])
    assert env.reasons == (R.PAGE_SIZE_ANOMALY,)
    assert len(transport.calls) == 2


def test_server_limit_larger_than_requested_is_anomaly():
    page = _page("transactions/transactions_page_1.json")
    page["pagination"]["limit"] = 50
    env, _, _ = _fetch([ok_json(page)])
    assert env.reasons == (R.PAGE_SIZE_ANOMALY,)


def test_server_capped_limit_is_followed():
    # We ask for 10 per page; the server caps at 4 and says so.
    env, transport, _ = _fetch(page_responses(), page_size=10)
    assert env.is_complete
    assert _offsets(transport) == [0, 4, 8]


def test_malformed_bare_list_page_is_incomplete():
    env, _, _ = _fetch(
        [fixture_response("transactions/transactions_malformed_page.json")]
    )
    assert env.reasons == (R.MALFORMED_PAGE,)
    assert env.records == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("pagination"),
        lambda p: p["pagination"].update(total=None),
        lambda p: p["pagination"].update(total=True),
        lambda p: p["pagination"].update(offset="0"),
        lambda p: p["pagination"].update(total=-1),
        lambda p: p.update(data={"not": "a list"}),
    ],
)
def test_malformed_pagination_fields_are_incomplete(mutate):
    page = _page("transactions/transactions_page_1.json")
    mutate(page)
    env, _, _ = _fetch([ok_json(page)])
    assert env.reasons == (R.MALFORMED_PAGE,)


def test_max_pages_bound_reports_incomplete():
    env, transport, _ = _fetch(page_responses(), max_pages=2)
    assert env.reasons == (R.MAX_PAGES_EXCEEDED,)
    assert len(transport.calls) == 2
    assert env.records == 8


@pytest.mark.parametrize("bad", [0, -1, 1001, True])
def test_max_pages_must_be_bounded(bad):
    reader, _, _ = make_reader()
    with pytest.raises(ValueError):
        fetch_transactions(reader, ACCOUNT_ID, max_pages=bad)


def test_cost_guard_denial_propagates_not_swallowed():
    reader, transport, _ = make_reader(also_block=("get_transactions",))
    with pytest.raises(CostGuardDenied):
        fetch_transactions(reader, ACCOUNT_ID)
    assert transport.calls == []


def test_incomplete_logs_reason_and_counts_only(caplog):
    with caplog.at_level(logging.INFO, logger="portfolio_utils.snaptrade"):
        _fetch([page_responses()[0], status(404)])
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "completeness=incomplete" in text
    assert "fetch_failed" in text
    assert ACCOUNT_ID not in text


# -- envelope invariants ----------------------------------------------------


def test_envelope_cannot_claim_complete_with_reasons():
    with pytest.raises(ValueError):
        ReadEnvelope(
            op_id="get_transactions",
            data=[],
            completeness=Completeness.COMPLETE,
            reasons=(R.MISSING_PAGE,),
            coverage=Coverage(),
            freshness=Freshness.UNKNOWN,
        )
    with pytest.raises(ValueError):
        ReadEnvelope(
            op_id="get_transactions",
            data=[],
            completeness=Completeness.INCOMPLETE,
            reasons=(),
            coverage=Coverage(),
            freshness=Freshness.UNKNOWN,
        )


def test_envelope_repr_hides_payload():
    env, _, _ = _fetch(page_responses())
    text = repr(env) + str(env)
    assert "CANARY" not in text
    assert "transaction_id" not in text


def test_envelope_carries_rate_limit_state():
    pages = [
        fixture_response(
            f, **{"X-RateLimit-Remaining": str(9 - i), "X-RateLimit-Limit": "250"}
        )
        for i, f in enumerate(PAGE_FILES)
    ]
    env, _, _ = _fetch(pages)
    assert env.rate_limit.remaining == 7
    assert env.rate_limit.limit == 250


# -- freshness --------------------------------------------------------------


def test_disabled_connection_200_is_stale_not_fresh():
    reader, _, _ = make_reader(
        [fixture_response("positions/positions_disabled_connection_200.json")]
    )
    env = fetch_snapshot(
        reader, "get_positions", ACCOUNT_ID, connection_is_disabled=True
    )
    assert env.is_complete
    assert env.freshness is Freshness.STALE_DISABLED_CONNECTION
    assert env.data_as_of == "2026-10-01T21:00:00Z"


def test_disabled_connection_transactions_are_stale():
    env, _, _ = _fetch(
        [fixture_response("transactions/transactions_disabled_connection_200.json")],
        connection_is_disabled=True,
    )
    assert env.is_complete
    assert env.freshness is Freshness.STALE_DISABLED_CONNECTION


def test_enabled_recent_positions_are_fresh():
    reader, _, clock = make_reader([fixture_response("positions/positions_all.json")])
    clock.now = assess_freshness_epoch("2026-12-16T09:00:00Z")
    env = fetch_snapshot(
        reader, "get_positions", ACCOUNT_ID, connection_is_disabled=False
    )
    assert env.freshness is Freshness.FRESH
    assert env.data_as_of == "2026-12-15T21:00:00Z"


def test_unknown_connection_state_is_never_fresh():
    reader, _, clock = make_reader([fixture_response("positions/positions_all.json")])
    clock.now = assess_freshness_epoch("2026-12-16T09:00:00Z")
    env = fetch_snapshot(
        reader, "get_positions", ACCOUNT_ID, connection_is_disabled=None
    )
    assert env.freshness is Freshness.UNKNOWN


def test_missing_data_freshness_is_unknown_not_fresh():
    reader, _, _ = make_reader(
        [fixture_response("positions/positions_missing_freshness.json")]
    )
    env = fetch_snapshot(
        reader, "get_positions", ACCOUNT_ID, connection_is_disabled=False
    )
    assert env.freshness is Freshness.UNKNOWN
    assert env.data_as_of is None


def test_balances_disabled_connection_is_stale():
    reader, _, _ = make_reader(
        [fixture_response("balances_v2/balances_v2_disabled_connection_200.json")]
    )
    env = fetch_snapshot(
        reader, "get_balances", ACCOUNT_ID, connection_is_disabled=True
    )
    assert env.freshness is Freshness.STALE_DISABLED_CONNECTION


def test_snapshot_shape_mismatch_is_incomplete():
    reader, _, _ = make_reader([ok_json({"unexpected": []})])
    env = fetch_snapshot(
        reader, "get_positions", ACCOUNT_ID, connection_is_disabled=False
    )
    assert env.reasons == (R.MALFORMED_PAGE,)


def test_snapshot_fetch_failure_is_incomplete():
    reader, _, _ = make_reader([status(403)])
    env = fetch_snapshot(
        reader, "get_balances", ACCOUNT_ID, connection_is_disabled=False
    )
    assert env.reasons == (R.FETCH_FAILED,)
    assert env.error_category == "forbidden"
    assert env.data is None


def test_snapshot_rejects_paged_or_unsupported_ops():
    reader, _, _ = make_reader()
    with pytest.raises(ValueError):
        fetch_snapshot(
            reader, "get_transactions", ACCOUNT_ID, connection_is_disabled=False
        )


def assess_freshness_epoch(iso: str) -> float:
    import datetime as dt

    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


@pytest.mark.parametrize(
    ("disabled", "as_of", "age_h", "expected"),
    [
        (True, "2026-12-16T00:00:00Z", 1, Freshness.STALE_DISABLED_CONNECTION),
        (None, "2026-12-16T00:00:00Z", 1, Freshness.UNKNOWN),
        (False, None, 1, Freshness.UNKNOWN),
        (False, "garbage", 1, Freshness.UNKNOWN),
        (False, "2026-12-16T00:00:00Z", 1, Freshness.FRESH),
        (False, "2026-12-16T00:00:00Z", 40, Freshness.STALE_AGED),
        # #1691: the shared inclusive boundary, exactly 36 h is stale.
        (False, "2026-12-16T00:00:00Z", 36 - 1 / 3600, Freshness.FRESH),
        (False, "2026-12-16T00:00:00Z", 36, Freshness.STALE_AGED),
        (False, "2026-12-16T00:00:00Z", -1, Freshness.UNKNOWN),
    ],
)
def test_assess_freshness_matrix(disabled, as_of, age_h, expected):
    base = assess_freshness_epoch("2026-12-16T00:00:00Z")
    assert (
        assess_freshness(
            connection_is_disabled=disabled, data_as_of=as_of, now=base + age_h * 3600
        )
        is expected
    )


def test_connection_disabled_lookup():
    payload = [
        {"id": AUTH_ID, "disabled": True},
        {"id": "00000000-0000-4000-8000-000000000102", "disabled": False},
        {"id": "00000000-0000-4000-8000-000000000103"},
    ]
    assert connection_disabled(payload, AUTH_ID) is True
    assert connection_disabled(payload, "00000000-0000-4000-8000-000000000102") is False
    assert connection_disabled(payload, "00000000-0000-4000-8000-000000000103") is None
    assert connection_disabled(payload, "00000000-0000-4000-8000-000000000999") is None
    assert connection_disabled({"not": "a list"}, AUTH_ID) is None


# -- coverage ---------------------------------------------------------------


def test_combine_reports_missing_coverage_as_incomplete():
    env, _, _ = _fetch(page_responses())
    other = "00000000-0000-4000-8000-000000000002"
    summary = combine(
        [env],
        requested=[
            f"get_transactions:{ACCOUNT_ID}",
            f"get_transactions:{other}",
        ],
    )
    assert summary.completeness is Completeness.INCOMPLETE
    assert summary.coverage.missing == (f"get_transactions:{other}",)
    assert R.NOT_FETCHED in summary.reasons


def test_combine_all_complete_is_complete():
    env, _, _ = _fetch(page_responses())
    summary = combine([env], requested=[f"get_transactions:{ACCOUNT_ID}"])
    assert summary.completeness is Completeness.COMPLETE


def test_combine_propagates_member_incompleteness():
    good, _, _ = _fetch(page_responses())
    bad, _, _ = _fetch([page_responses()[0], status(404)])
    summary = combine([good, bad], requested=[f"get_transactions:{ACCOUNT_ID}"])
    assert summary.completeness is Completeness.INCOMPLETE
    assert R.FETCH_FAILED in summary.reasons


def test_operation_denied_is_reexported_type():
    assert issubclass(CostGuardDenied, OperationDenied)
