"""Fixture corpus conforms to the pinned SnapTrade OpenAPI snapshot (#1546)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from .isolation import (
    CANARY_ACCOUNT_NUMBER,
    CANARY_AMOUNT,
    CANARY_SYMBOL,
    FIXTURES_DIR,
    load_fixture,
    load_manifest,
)
from .openapi_support import load_spec, validator_for

MANIFEST = load_manifest()
ENTRIES: list[dict[str, Any]] = MANIFEST["fixtures"]
FORBIDDEN_PATH_PARTS = ("orders/recent", "refresh", "trade", "transfer", "connections")

# Edge cases the corpus must cover (PRD sec 18 matrix + additional edge cases).
REQUIRED_EDGES = {
    "empty_account_complete",
    "initial_sync_incomplete_empty_account",
    "empty_array_initial_sync",
    "zero_units",
    "zero_vs_null",
    "null_fields",
    "missing_fields",
    "unsupported_instrument",
    "unknown_currency",
    "multi_currency_cash",
    "negative_margin_cash",
    "buying_power_not_cash",
    "same_ticker_different_instrument",
    "joint_account_duplicate_connection",
    "colliding_last_four",
    "disabled_connection_stale_200",
    "missing_source_timestamp",
    "pagination_multi_page",
    "new_activity_between_pages",
    "malformed_page_bare_list",
    "provider_correction_same_id",
    "reversal",
    "genuine_identical_events",
    "fee_in_amount_and_fee_field",
    "dst_boundary_date_only",
    "transfer_pair",
    "split",
    "option_event",
    "dividend_reinvestment",
    "tax_lots_empty_list",
    "tax_lots_omitted_for_position",
    "tax_lots_feature_disabled",
    "executed_only_listing",
    "empty_orders_not_proof_of_no_open_orders",
    "partial_fill",
    "rate_limited",
    "auth_failure",
    "clock_signing_error",
    "server_error",
    "brokerage_unavailable",
}


def _schema(entry: dict[str, Any]) -> Any:
    inline = MANIFEST["schemas"].get(entry["schema"])
    return inline if inline is not None else entry["schema"]


@pytest.mark.parametrize("entry", ENTRIES, ids=[e["file"] for e in ENTRIES])
def test_fixture_matches_pinned_schema(entry: dict[str, Any]) -> None:
    errors = list(
        validator_for(_schema(entry)).iter_errors(load_fixture(entry["file"]))
    )
    if entry["conformance"] == "invalid":
        assert errors, f"{entry['file']} is meant to violate the schema but passes"
    else:
        assert not errors, "; ".join(
            f"{'/'.join(map(str, e.absolute_path))}: {e.message[:120]}"
            for e in errors[:5]
        )


def test_validator_rejects_a_bad_decimal_and_a_wrong_type() -> None:
    good = load_fixture("balances_v2/balances_v2.json")
    validator = validator_for("AccountBalancesV2Response")
    assert not list(validator.iter_errors(good))
    bad = json.loads(json.dumps(good, default=str))
    bad["net_value"]["amount"] = "12,5"
    assert list(validator.iter_errors(bad))
    bad = json.loads(json.dumps(good, default=str))
    bad["cash"] = "none"
    assert list(validator.iter_errors(bad))


def test_every_fixture_file_is_in_the_manifest() -> None:
    on_disk = {
        p.relative_to(FIXTURES_DIR).as_posix()
        for p in FIXTURES_DIR.rglob("*.json")
        if p.name != "manifest.json"
    }
    assert on_disk == {e["file"] for e in ENTRIES}


def test_manifest_operations_exist_in_the_pinned_spec_and_are_allowed() -> None:
    paths = load_spec()["paths"]
    schemas = load_spec()["components"]["schemas"]
    for entry in ENTRIES:
        assert entry["path"] in paths, entry["path"]
        assert entry["method"].lower() in paths[entry["path"]], entry["file"]
        assert entry["schema"] in schemas or entry["schema"] in MANIFEST["schemas"]
        assert not any(part in entry["path"] for part in FORBIDDEN_PATH_PARTS)


def test_required_operations_and_error_statuses_are_covered() -> None:
    paths = {e["path"] for e in ENTRIES}
    assert {
        "/accounts",
        "/accounts/{accountId}/positions/all",
        "/accounts/{accountId}/balances/v2",
        "/accounts/{accountId}/transactions",
        "/accounts/{accountId}/orders/all",
    } <= paths
    statuses = {e["status"] for e in ENTRIES}
    assert {200, 401, 429, 503} <= statuses and statuses & {500, 502, 504}
    assert any("tax_lots" in e["file"] for e in ENTRIES)
    assert [e for e in ENTRIES if "disabled_connection_stale_200" in e["edges"]]


def test_prd_section_18_edge_cases_are_covered() -> None:
    covered = {edge for e in ENTRIES for edge in e["edges"]}
    assert covered >= REQUIRED_EDGES, sorted(REQUIRED_EDGES - covered)


def test_rate_limit_fixture_carries_retry_after() -> None:
    entry = next(e for e in ENTRIES if e["status"] == 429)
    assert int(entry["headers"]["Retry-After"]) > 0


def test_transaction_pages_chain_consistently() -> None:
    pages = sorted((e for e in ENTRIES if e.get("page")), key=lambda e: e["page"])
    assert len(pages) >= 3
    seen: list[str] = []
    expected_offset = 0
    for entry in pages:
        body = load_fixture(entry["file"])
        page = body["pagination"]
        assert page["offset"] == expected_offset
        assert page["total"] == 11
        expected_offset += len(body["data"])
        seen += [t["transaction_id"] for t in body["data"]]
    assert expected_offset == 11 and len(set(seen)) == 11
    shifted = load_fixture("transactions/transactions_page_2_shifted.json")
    assert shifted["data"][0]["transaction_id"] in seen[:4]  # overlap after shift
    assert shifted["pagination"]["total"] == 12


def test_money_is_decimal_strings_not_floats() -> None:
    for entry in ENTRIES:
        if entry["conformance"] == "invalid":
            continue
        text = (FIXTURES_DIR / entry["file"]).read_text(encoding="utf-8")
        # Account.balance.total.amount is a spec 'number'; everything else is a string.
        floats = re.findall(r'"(?:amount|units|price|cost_basis|fee)":\s*-?\d', text)
        assert not floats or entry["path"] == "/accounts", entry["file"]


def test_canaries_are_present_and_documented() -> None:
    blob = "\n".join(
        p.read_text(encoding="utf-8") for p in FIXTURES_DIR.rglob("*.json")
    )
    readme = (FIXTURES_DIR / "README.md").read_text(encoding="utf-8")
    for canary in (CANARY_ACCOUNT_NUMBER, CANARY_SYMBOL, CANARY_AMOUNT):
        assert canary in blob
        assert canary in readme


def test_no_real_looking_identifiers_in_fixtures() -> None:
    for path in FIXTURES_DIR.rglob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "://" not in text and "@" not in text, path.name
        assert not re.search(r"\d{3}-\d{2}-\d{4}", text), path.name  # SSN shape
