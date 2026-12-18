"""Canonical read service (#1560, FS-019): cache_state, generation-bound pages.

Network is denied by the folder's autouse isolation fixture; the repository is
the in-memory fake in ``read_api_fakes`` (same owner-scoped contract as SQL).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from portfolio_utils.portfolio_db.read_api import errors
from portfolio_utils.portfolio_db.read_api.service import ReadService

from .read_api_fakes import (
    ACCOUNT,
    DEPOSIT_ACCOUNT,
    NOW,
    OTHER_ACCOUNT,
    OWNER,
    UNKNOWN_ACCOUNT,
    FakeRepository,
    generation,
    position,
    seeded_store,
)


@pytest.fixture
def store():
    return seeded_store()


@pytest.fixture
def svc(store):
    return ReadService(FakeRepository(store), clock=lambda: NOW)


def test_hit_returns_envelope_with_exact_decimal_strings(svc):
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["cache_state"] == "hit"
    assert set(env) >= {"data", "pagination", "meta", "errors", "warnings"}
    row = env["data"][0]
    assert row["units"] == "10.500000000000" and row["units_state"] == "value"
    assert row["market_value"] == "0.00000000"  # a real zero stays a zero
    assert (row["price"], row["price_state"]) == (None, "unsupported")
    assert (row["cost_basis_total"], row["cost_basis_total_state"]) == (None, "null")
    assert row["cost_basis_per_unit_state"] == "absent"
    assert env["meta"]["generation"]["id"] == generation(1)["id"]
    assert env["meta"]["coverage"] == {"completeness": "complete", "row_count": 3}
    assert env["privacy_classification"] == "private_no_model"


def test_rows_are_in_stable_key_order(svc):
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    ids = [r["instrument_id"] for r in env["data"]]
    assert ids == sorted(ids)


def test_unreported_currency_is_xxx(store, svc):
    gen = generation(1)
    store.positions[(OWNER, gen["snapshot_id"])] = [position(1, currency="")]
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["data"][0]["currency"] == "XXX"


def test_known_account_never_published_is_miss_not_zero_holdings(store, svc):
    del store.generations[(OWNER, ACCOUNT, "positions")]
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["cache_state"] == "miss"
    assert env["data"] is None
    assert env["meta"]["coverage"] is None
    assert "positions" not in store.calls


def test_complete_empty_generation_is_verified_empty_with_evidence(store, svc):
    gen = generation(2, completeness="complete_empty", row_count=0)
    store.generations[(OWNER, ACCOUNT, "positions")] = gen
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["cache_state"] == "verified-empty"
    assert env["data"] == []
    assert env["meta"]["coverage"] == {"completeness": "complete_empty", "row_count": 0}


def test_old_generation_is_stale_with_warning_and_still_served(store, svc):
    old = NOW - timedelta(hours=37)
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(
        1, retrieved_at=old, valid_as_of=old, source_as_of=old
    )
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["cache_state"] == "stale"
    assert [w["code"] for w in env["warnings"]] == ["stale"]
    assert len(env["data"]) == 3


def test_fresh_generation_just_inside_threshold_is_hit(store, svc):
    recent = NOW - timedelta(hours=35)
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(
        1, retrieved_at=recent
    )
    assert svc.read_resource(OWNER, ACCOUNT, "positions")["cache_state"] == "hit"


def test_resource_the_account_kind_cannot_have_is_unsupported(store, svc):
    env = svc.read_resource(OWNER, DEPOSIT_ACCOUNT, "positions")
    assert env["cache_state"] == "unsupported"
    assert env["data"] is None
    assert "generation:positions" not in store.calls


def test_orders_are_unsupported_d6(svc):
    assert svc.read_resource(OWNER, ACCOUNT, "orders")["cache_state"] == "unsupported"


def test_db_outage_is_unavailable_never_empty_success(store, svc):
    store.down = True
    with pytest.raises(errors.Unavailable) as info:
        svc.read_resource(OWNER, ACCOUNT, "positions")
    assert info.value.retryable and info.value.status == 503


@pytest.mark.parametrize("account", [OTHER_ACCOUNT, UNKNOWN_ACCOUNT, "not-a-uuid"])
def test_unknown_and_other_owners_accounts_are_identical_not_found(svc, account):
    with pytest.raises(errors.NotFound) as info:
        svc.read_resource(OWNER, account, "positions")
    assert str(info.value) == "not found"
    with pytest.raises(errors.NotFound) as info2:
        svc.get_account(OWNER, account)
    assert str(info2.value) == "not found"


def test_unknown_resource_is_not_found(svc):
    with pytest.raises(errors.NotFound):
        svc.read_resource(OWNER, ACCOUNT, "secrets")


def test_pages_walk_the_generation_without_gaps_or_repeats(svc):
    first = svc.read_resource(OWNER, ACCOUNT, "positions", limit=2)
    assert len(first["data"]) == 2
    cursor = first["pagination"]["next_cursor"]
    assert cursor and first["pagination"]["generation_id"] == generation(1)["id"]
    second = svc.read_resource(OWNER, ACCOUNT, "positions", cursor=cursor, limit=2)
    assert second["pagination"]["next_cursor"] is None
    ids = [r["instrument_id"] for r in first["data"] + second["data"]]
    assert len(ids) == len(set(ids)) == 3


def test_generation_switch_mid_pagination_is_refused_never_mixed(store, svc):
    first = svc.read_resource(OWNER, ACCOUNT, "positions", limit=2)
    newer = generation(2)
    store.generations[(OWNER, ACCOUNT, "positions")] = newer
    store.positions[(OWNER, newer["snapshot_id"])] = [position(9)]
    with pytest.raises(errors.GenerationChanged) as info:
        svc.read_resource(
            OWNER,
            ACCOUNT,
            "positions",
            cursor=first["pagination"]["next_cursor"],
            limit=2,
        )
    assert info.value.status == 409 and info.value.retryable
    assert store.calls.count("positions") == 1  # the newer rows were never read


def test_generation_withdrawn_mid_pagination_is_refused(store, svc):
    first = svc.read_resource(OWNER, ACCOUNT, "positions", limit=2)
    del store.generations[(OWNER, ACCOUNT, "positions")]
    with pytest.raises(errors.GenerationChanged):
        svc.read_resource(
            OWNER, ACCOUNT, "positions", cursor=first["pagination"]["next_cursor"]
        )


def test_cursor_bound_to_scope(store, svc):
    first = svc.read_resource(OWNER, ACCOUNT, "positions", limit=2)
    cursor = first["pagination"]["next_cursor"]
    with pytest.raises(errors.InvalidCursor):
        svc.read_resource(OWNER, ACCOUNT, "balances", cursor=cursor)
    with pytest.raises(errors.InvalidCursor):
        svc.read_resource(
            OWNER,
            ACCOUNT,
            "positions",
            cursor=cursor,
            as_of=datetime(2026, 12, 17, 9, tzinfo=timezone.utc),
        )


@pytest.mark.parametrize("limit", [0, -1, 501])
def test_limit_bounds(svc, limit):
    with pytest.raises(errors.InvalidRequest):
        svc.read_resource(OWNER, ACCOUNT, "positions", limit=limit)


def test_as_of_reads_the_generation_effective_then(store, svc):
    g1 = generation(
        1,
        published_at=datetime(2026, 12, 10),
        superseded_at=datetime(2026, 12, 15),
    )
    g2 = generation(2, published_at=datetime(2026, 12, 15))
    store.history[(OWNER, ACCOUNT, "positions")] = [g1, g2]
    store.positions[(OWNER, g2["snapshot_id"])] = [position(5)]
    then = datetime(2026, 12, 12, tzinfo=timezone.utc)
    env = svc.read_resource(OWNER, ACCOUNT, "positions", as_of=then)
    assert env["meta"]["generation"]["id"] == g1["id"]
    assert env["meta"]["as_of"] == "2026-12-12T00:00:00Z"
    now_env = svc.read_resource(
        OWNER, ACCOUNT, "positions", as_of=datetime(2026, 12, 16, tzinfo=timezone.utc)
    )
    assert now_env["meta"]["generation"]["id"] == g2["id"]


def test_naive_as_of_is_refused(svc):
    with pytest.raises(errors.InvalidRequest):
        svc.read_resource(OWNER, ACCOUNT, "positions", as_of=datetime(2026, 12, 1))


def test_balances_keep_vstate_and_sign_convention(store, svc):
    gen = generation(3)
    store.generations[(OWNER, ACCOUNT, "balances")] = gen
    store.balances[(OWNER, gen["snapshot_id"])] = [
        {
            "component": "cash",
            "currency": "USD",
            "amount": Decimal("0E-8"),
            "amount_state": "value",
            "sign_convention": "asset_positive",
        },
        {
            "component": "buying_power",
            "currency": "XXX",
            "amount": None,
            "amount_state": "unsupported",
            "sign_convention": "asset_positive",
        },
    ]
    env = svc.read_resource(OWNER, ACCOUNT, "balances")
    by = {r["component"]: r for r in env["data"]}
    assert by["cash"]["amount"] == "0.00000000"
    assert by["buying_power"] == {
        "component": "buying_power",
        "currency": "XXX",
        "amount": None,
        "amount_state": "unsupported",
        "sign_convention": "asset_positive",
    }


def _activity(n: int, day: date, **kw):
    row = {
        "id": f"50000000-0000-4000-8000-{n:012d}",
        "activity_class": "dividend",
        "trade_date": day,
        "trade_at": None,
        "time_precision": "date",
        "settle_date": None,
        "instrument_id": None,
        "revision_no": 1,
        "valid_as_of": datetime(2026, 12, 1),
        "observed_at": datetime(2026, 12, 2),
        "original_type": "DIV",
        "description": None,
        "currency": "USD",
    }
    for col in ("units", "price", "fee", "commission", "accrued_interest", "fx_rate"):
        row[col], row[f"{col}_state"] = None, "absent"
    row["amount"], row["amount_state"] = Decimal("1.25000000"), "value"
    row.update(kw)
    return row


def test_activities_filtered_paged_and_bound_to_their_generation(store, svc):
    store.generations[(OWNER, ACCOUNT, "activities")] = generation(
        4, snapshot_id=None, completeness=None, row_count=None, source_kind=None
    )
    store.activities[(OWNER, ACCOUNT)] = [
        _activity(1, date(2026, 11, 1)),
        _activity(2, date(2026, 11, 1)),  # same day: tie broken by id
        _activity(3, date(2026, 11, 5)),
        _activity(4, date(2026, 12, 9)),
    ]
    page = svc.read_resource(
        OWNER, ACCOUNT, "activities", limit=2, end_date=date(2026, 11, 30)
    )
    assert [r["amount"] for r in page["data"]] == ["1.25000000", "1.25000000"]
    nxt = svc.read_resource(
        OWNER,
        ACCOUNT,
        "activities",
        cursor=page["pagination"]["next_cursor"],
        limit=2,
        end_date=date(2026, 11, 30),
    )
    days = [r["trade_date"] for r in page["data"] + nxt["data"]]
    assert days == ["2026-11-01", "2026-11-01", "2026-11-05"]
    with pytest.raises(errors.InvalidCursor):  # the date window is in scope
        svc.read_resource(
            OWNER, ACCOUNT, "activities", cursor=page["pagination"]["next_cursor"]
        )


def test_activities_published_but_empty_is_verified_empty(store, svc):
    store.generations[(OWNER, ACCOUNT, "activities")] = generation(
        4, snapshot_id=None, completeness=None, row_count=None, source_kind=None
    )
    env = svc.read_resource(OWNER, ACCOUNT, "activities")
    assert env["cache_state"] == "verified-empty" and env["data"] == []


def test_date_window_only_for_activities(svc):
    with pytest.raises(errors.InvalidRequest):
        svc.read_resource(OWNER, ACCOUNT, "positions", start_date=date(2026, 1, 1))


def test_partial_generation_is_flagged(store, svc):
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(
        1, completeness="partial"
    )
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert "incomplete_generation" in [w["code"] for w in env["warnings"]]


def test_accounts_list_is_owner_scoped_and_paged(svc):
    env = svc.list_accounts(OWNER, limit=1)
    assert [a["id"] for a in env["data"]] == [ACCOUNT]
    env2 = svc.list_accounts(OWNER, cursor=env["pagination"]["next_cursor"], limit=1)
    assert [a["id"] for a in env2["data"]] == [DEPOSIT_ACCOUNT]
    assert env2["pagination"]["next_cursor"] is None
    assert "legacy_label" not in env["data"][0]
    assert env["privacy_classification"] == "private_no_model"


def test_account_detail(svc):
    env = svc.get_account(OWNER, ACCOUNT)
    assert env["data"]["id"] == ACCOUNT and env["cache_state"] == "hit"


def _published_activities(store, n=3):
    store.generations[(OWNER, ACCOUNT, "activities")] = generation(
        4, snapshot_id=None, completeness=None, row_count=None, source_kind=None
    )
    store.activities[(OWNER, ACCOUNT)] = [
        _activity(i, date(2026, 11, i)) for i in range(1, n + 1)
    ]


def test_activity_correction_mid_pagination_is_refused(store, svc):
    _published_activities(store)
    first = svc.read_resource(OWNER, ACCOUNT, "activities", limit=2)
    # a correction flips one activity to revision 2 under the SAME generation
    rows = store.activities[(OWNER, ACCOUNT)]
    rows[2] = {**rows[2], "revision_no": 2, "amount": Decimal("9.00000000")}
    with pytest.raises(errors.GenerationChanged):
        svc.read_resource(
            OWNER,
            ACCOUNT,
            "activities",
            cursor=first["pagination"]["next_cursor"],
            limit=2,
        )


def test_activity_pages_continue_when_nothing_changed(store, svc):
    _published_activities(store)
    first = svc.read_resource(OWNER, ACCOUNT, "activities", limit=2)
    assert first["pagination"]["generation_id"] == generation(4)["id"]
    nxt = svc.read_resource(
        OWNER, ACCOUNT, "activities", cursor=first["pagination"]["next_cursor"]
    )
    assert len(nxt["data"]) == 1


def test_activities_as_of_reads_history_not_todays_revisions(store, svc):
    """#1684 replaces the #1560 refusal: as_of resolves over the intervals."""
    _published_activities(store)
    env = svc.read_resource(
        OWNER,
        ACCOUNT,
        "activities",
        as_of=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    # no interval recorded for the chain: a plain miss, never today's rows
    assert (env["cache_state"], env["data"]) == ("miss", None)
    assert "activities" not in store.calls


def test_empty_date_window_is_not_claimed_verified_empty(store, svc):
    _published_activities(store)
    env = svc.read_resource(
        OWNER,
        ACCOUNT,
        "activities",
        start_date=date(2020, 1, 1),
        end_date=date(2020, 2, 1),
    )
    assert env["data"] == [] and env["cache_state"] == "hit"


def test_excluded_account_is_not_found_by_id(store, svc):
    store.accounts[OWNER][0] = {**store.accounts[OWNER][0], "lifecycle": "excluded"}
    with pytest.raises(errors.NotFound):
        svc.get_account(OWNER, ACCOUNT)
    with pytest.raises(errors.NotFound):
        svc.read_resource(OWNER, ACCOUNT, "positions")


@pytest.mark.parametrize(
    "edge",
    [
        datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5))),
        datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-5))),
    ],
)
def test_as_of_at_date_limits_is_invalid_request_not_overflow(svc, edge):
    with pytest.raises(errors.InvalidRequest):
        svc.read_resource(OWNER, ACCOUNT, "positions", as_of=edge)


# ---- #1640: owner-approved pointer rollback label -------------------------------


def test_rolled_back_generation_is_labelled(store, svc):
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(1, newer_published=1)
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["meta"]["generation"]["rolled_back"] is True
    assert "rolled_back" in [w["code"] for w in env["warnings"]]


def test_head_generation_is_not_labelled(store, svc):
    store.generations[(OWNER, ACCOUNT, "positions")] = generation(1, newer_published=0)
    env = svc.read_resource(OWNER, ACCOUNT, "positions")
    assert env["meta"]["generation"]["rolled_back"] is False
    assert "rolled_back" not in [w["code"] for w in env["warnings"]]
