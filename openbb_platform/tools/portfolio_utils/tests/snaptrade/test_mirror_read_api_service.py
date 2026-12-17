"""Restricted mirror read service (#1561, FS-020).

Metadata only: capabilities, coverage, sync status and batch receipts over
``openbb_snaptrade_cache``. Binding scoped, enveloped, labelled
``private_no_model`` and ``unaccepted``; never payloads, provider ids or
financial values.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import hashlib
import json

import pytest
from portfolio_utils.ai_privacy import CLASSIFICATION_KEY, PRIVATE_NO_MODEL
from portfolio_utils.portfolio_db.read_api.errors import (
    InvalidCursor,
    InvalidRequest,
    NotFound,
    Unavailable,
)
from portfolio_utils.snaptrade_cache.read_api import service as svc_mod
from portfolio_utils.snaptrade_cache.read_api.service import (
    MirrorReadService,
    MirrorScope,
    account_ref,
)

from .mirror_read_fakes import (
    BATCH,
    BINDING,
    OTHER_BATCH,
    OTHER_BINDING,
    OTHER_RUN,
    OWNER,
    REMOTE_ACCOUNT,
    RUN_1,
    RUN_2,
    FakeMirrorRepository,
    MirrorStore,
    seeded_store,
)

KEY = b"synthetic-ref-key-0001-0123456789abcdef"
OTHER_KEY = b"synthetic-ref-key-0002-0123456789abcdef"
SCOPE = MirrorScope(OWNER, BINDING, KEY)


@pytest.fixture
def store():
    return seeded_store()


@pytest.fixture
def svc(store):
    return MirrorReadService(FakeMirrorRepository(store))


def _text(body) -> str:
    return json.dumps(body, sort_keys=True)


def _assert_labels(body):
    assert body["meta"][CLASSIFICATION_KEY] == PRIVATE_NO_MODEL
    assert body[CLASSIFICATION_KEY] == PRIVATE_NO_MODEL
    assert body["source_lineage"] == ["openbb_snaptrade_cache"]
    assert body["meta"]["authority"] == "source_mirror"
    assert body["meta"]["acceptance"] == "unaccepted"
    assert body["errors"] == []


# ---- capabilities -------------------------------------------------------------


def test_capabilities_latest_revision_and_binding_scope(svc):
    body = svc.capabilities(SCOPE)
    _assert_labels(body)
    assert body["cache_state"] == "hit"
    by_res = {r["resource"]: r for r in body["data"]}
    assert set(by_res) == {"positions", "orders", "accounts"}
    # revision 2 supersedes revision 1 (unverified -> verified_supported)
    assert by_res["positions"]["support_state"] == "verified_supported"
    assert by_res["positions"]["observed_revision"] == 2
    assert by_res["orders"]["support_state"] == "unsupported"
    assert by_res["positions"]["supported_fields"] == ["units", "price"]
    # connection-level row has no account
    assert by_res["accounts"]["account_ref"] is None


def test_capabilities_never_expose_remote_ids_or_binding(svc):
    text = _text(svc.capabilities(SCOPE))
    assert REMOTE_ACCOUNT not in text
    assert BINDING not in text
    assert OTHER_BINDING not in text


def test_account_ref_is_opaque_stable_and_binding_bound():
    ref = account_ref(KEY, BINDING, REMOTE_ACCOUNT)
    assert ref == account_ref(KEY, BINDING, REMOTE_ACCOUNT)  # stable, same key
    assert ref != account_ref(KEY, OTHER_BINDING, REMOTE_ACCOUNT)
    assert ref.startswith("acct_") and REMOTE_ACCOUNT not in ref
    assert account_ref(KEY, BINDING, "") is None


def test_account_ref_depends_on_the_key():
    assert account_ref(KEY, BINDING, REMOTE_ACCOUNT) != account_ref(
        OTHER_KEY, BINDING, REMOTE_ACCOUNT
    )
    # not the unkeyed digest: a guessed remote id cannot be confirmed
    plain = hashlib.sha256(
        f"openbb-mirror-account-ref:v2:{BINDING}:{REMOTE_ACCOUNT}".encode()
    ).hexdigest()[:24]
    assert account_ref(KEY, BINDING, REMOTE_ACCOUNT) != "acct_" + plain


def test_service_refs_follow_the_scope_key(svc):
    a = svc.receipt(SCOPE, BATCH)["data"]["account_ref"]
    b = svc.receipt(MirrorScope(OWNER, BINDING, OTHER_KEY), BATCH)["data"]
    assert a == account_ref(KEY, BINDING, REMOTE_ACCOUNT)
    assert b["account_ref"] != a


@pytest.mark.parametrize(
    "key", [b"", b"short", "a-str-key-of-sufficient-length-123456"]
)
def test_account_ref_refuses_missing_or_short_key(key):
    with pytest.raises(ValueError):
        account_ref(key, BINDING, REMOTE_ACCOUNT)


def test_scope_repr_hides_key():
    assert KEY.decode() not in repr(SCOPE) and "ref_key" not in repr(SCOPE)


def test_other_binding_sees_only_its_rows(store):
    svc = MirrorReadService(FakeMirrorRepository(store))
    body = svc.capabilities(MirrorScope(OWNER, OTHER_BINDING, KEY))
    assert len(body["data"]) == 1


def test_supported_fields_drop_non_identifier_values(store, svc):
    store.capabilities[1]["supported_fields"] = json.dumps(
        ["units", "Acct 12345678 balance 99.10", 7, "price"]
    )
    row = next(
        r for r in svc.capabilities(SCOPE)["data"] if r["resource"] == "positions"
    )
    assert row["supported_fields"] == ["units", "price"]


def test_capabilities_empty_is_miss_not_hit():
    svc = MirrorReadService(FakeMirrorRepository(MirrorStore()))
    body = svc.capabilities(SCOPE)
    assert body["cache_state"] == "miss"
    assert body["data"] == []


def test_capabilities_pagination(svc):
    first = svc.capabilities(SCOPE, limit=2)
    assert len(first["data"]) == 2
    nxt = first["pagination"]["next_cursor"]
    assert nxt
    second = svc.capabilities(SCOPE, cursor=nxt, limit=2)
    assert len(second["data"]) == 1
    assert second["pagination"]["next_cursor"] is None
    seen = {r["resource"] for r in first["data"] + second["data"]}
    assert seen == {"positions", "orders", "accounts"}


# ---- coverage -----------------------------------------------------------------


def test_coverage_newest_first_sentinel_windows_are_null(svc):
    body = svc.coverage(SCOPE)
    _assert_labels(body)
    rows = body["data"]
    assert [r["resource"] for r in rows] == [
        "transactions",
        "balances_v2",
        "positions_all",
    ]
    txn, bal, pos = rows
    assert pos["window_start"] is None and pos["window_end"] is None
    assert txn["window_start"] == "2026-01-01"
    assert txn["returned_end"] == "2026-12-15"
    assert bal["state"] == "verified_empty"
    assert pos["receipt_id"] == BATCH
    assert pos["complete_through"] == "2026-12-16"
    assert pos["recorded_at"].endswith("Z")
    assert REMOTE_ACCOUNT not in _text(body)


def test_coverage_resource_filter_and_validation(svc):
    body = svc.coverage(SCOPE, resource="balances_v2")
    assert [r["resource"] for r in body["data"]] == ["balances_v2"]
    with pytest.raises(InvalidRequest):
        svc.coverage(SCOPE, resource="x' OR 1=1 --")


def test_coverage_cursor_is_scope_bound(svc):
    nxt = svc.coverage(SCOPE, limit=1)["pagination"]["next_cursor"]
    assert svc.coverage(SCOPE, cursor=nxt, limit=1)["data"]
    with pytest.raises(InvalidCursor):
        svc.coverage(SCOPE, cursor=nxt, resource="balances_v2", limit=1)
    with pytest.raises(InvalidCursor):
        svc.capabilities(SCOPE, cursor=nxt)


def test_coverage_cursor_needs_integer_key(svc):
    from portfolio_utils.portfolio_db.read_api import codec

    bad = codec.encode_cursor("coverage|", None, ["1 OR 1=1"])
    with pytest.raises(InvalidCursor):
        svc.coverage(SCOPE, cursor=bad)


# ---- sync status --------------------------------------------------------------


def test_sync_status_summary_and_runs(svc):
    body = svc.sync_status(SCOPE)
    _assert_labels(body)
    assert body["cache_state"] == "hit"
    assert [r["id"] for r in body["data"]] == [RUN_2, RUN_1]
    summary = body["meta"]["summary"]
    assert summary["provider"] == "snaptrade"
    assert summary["read_only"] is True
    assert summary["state_counts"] == {"complete": 1, "failed": 1}
    assert summary["last_success_at"] == "2026-12-16T08:00:00Z"
    assert body["data"][0]["error_class"] == "rate_limited"
    assert OTHER_RUN not in _text(body)


def test_sync_counters_allowlisted_integer_counts_only(svc):
    counters = svc.sync_status(SCOPE)["data"][0]["counters"]
    assert counters == {"pages": 4, "requests": 5}  # market_value dropped


@pytest.mark.parametrize(
    "raw",
    ['{"pages": 1.5}', '{"pages": -1}', '{"pages": true}', "not json", "[1,2]"],
)
def test_sync_counters_reject_non_counts(store, svc, raw):
    store.runs[1]["counters"] = raw
    assert svc.sync_status(SCOPE)["data"][0]["counters"] == {}


def test_error_class_free_text_is_collapsed(store, svc):
    store.runs[1]["error_class"] = "acct 12345678 failed: $99"
    assert svc.sync_status(SCOPE)["data"][0]["error_class"] == "other"


def test_sync_status_never_synced_is_miss():
    body = MirrorReadService(FakeMirrorRepository(MirrorStore())).sync_status(SCOPE)
    assert body["cache_state"] == "miss"
    assert body["meta"]["summary"]["last_success_at"] is None


def test_sync_status_pagination(svc):
    first = svc.sync_status(SCOPE, limit=1)
    second = svc.sync_status(SCOPE, cursor=first["pagination"]["next_cursor"], limit=1)
    assert [r["id"] for r in first["data"] + second["data"]] == [RUN_2, RUN_1]
    assert second["pagination"]["next_cursor"] is None


# ---- receipts -----------------------------------------------------------------


def test_receipt_metadata_only(svc):
    body = svc.receipt(SCOPE, BATCH)
    _assert_labels(body)
    data = body["data"]
    assert data["id"] == BATCH
    assert data["completion_state"] == "complete"
    assert data["row_count"] == 7
    assert data["has_payload_set"] is True
    assert data["account_ref"] == account_ref(KEY, BINDING, REMOTE_ACCOUNT)
    forbidden = {"payload_set_hmac", "content_sha256", "binding_id"}
    assert not forbidden & set(data)
    assert REMOTE_ACCOUNT not in _text(body)


@pytest.mark.parametrize("rid", [OTHER_BATCH, "not-a-uuid", "", "../x"])
def test_receipt_foreign_or_malformed_is_not_found(svc, rid):
    with pytest.raises(NotFound):
        svc.receipt(SCOPE, rid)


# ---- limits, outage ----------------------------------------------------------


@pytest.mark.parametrize("limit", [0, -1, svc_mod.MAX_LIMIT + 1, True, "5"])
def test_limit_caps(svc, limit):
    with pytest.raises(InvalidRequest):
        svc.coverage(SCOPE, limit=limit)


def test_outage_is_unavailable_and_no_rows(store, svc):
    store.unavailable = True
    for call in (
        lambda: svc.capabilities(SCOPE),
        lambda: svc.coverage(SCOPE),
        lambda: svc.sync_status(SCOPE),
        lambda: svc.receipt(SCOPE, BATCH),
    ):
        with pytest.raises(Unavailable):
            call()
