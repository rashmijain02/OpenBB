"""Network-denied contract suite of the snaptrade_cached provider (#1562, AT-28).

Every fetcher reads the canonical ``openbb_portfolio`` store through the
FS-019 read service only. The suite drives hit, miss, stale, verified-empty,
unsupported, foreign-account and DB-outage reads with the FS-006 socket block
active and proves that no read ever reaches a network client or upstream: a
miss or an outage answers with ``cache_state``, never with a refresh.

All rows are synthetic.
"""

# ruff: noqa: D101, D102, D103
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from openbb_snaptrade_cached.models.accounts import SnapTradeCachedAccountsFetcher
from openbb_snaptrade_cached.models.activities import (
    SnapTradeCachedActivitiesFetcher,
)
from openbb_snaptrade_cached.models.balances import SnapTradeCachedBalancesFetcher
from openbb_snaptrade_cached.models.positions import SnapTradeCachedPositionsFetcher
from openbb_snaptrade_cached.utils import reader
from portfolio_utils import ai_privacy
from portfolio_utils.portfolio_db.read_api.errors import Unavailable
from portfolio_utils.portfolio_db.read_api.service import ReadService

OWNER = "00000000-0000-4000-8000-000000000001"
OTHER_OWNER = "00000000-0000-4000-8000-000000000002"
ACCOUNT = "10000000-0000-4000-8000-000000000001"
DEPOSIT = "10000000-0000-4000-8000-000000000002"
EMPTY = "10000000-0000-4000-8000-000000000003"
NEVER = "10000000-0000-4000-8000-000000000004"
FOREIGN = "10000000-0000-4000-8000-000000000009"
NOW = datetime(2026, 12, 17, 12, 0, 0)
SYMBOL = "CNRYX"
AMOUNT = Decimal("987654.321")


def _gen(n: int, **kw: Any) -> dict[str, Any]:
    row = {
        "id": f"30000000-0000-4000-8000-{n:012d}",
        "generation_no": n,
        "snapshot_id": f"40000000-0000-4000-8000-{n:012d}",
        "valid_as_of": datetime(2026, 12, 17, 7, 0, 0),
        "published_at": datetime(2026, 12, 17, 8, 0, 0),
        "superseded_at": None,
        "completeness": "complete",
        "row_count": 1,
        "source_kind": "snaptrade",
        "retrieved_at": datetime(2026, 12, 17, 7, 30, 0),
        "source_as_of": datetime(2026, 12, 17, 7, 0, 0),
    }
    row.update(kw)
    return row


def _account(account_id: str, kind: str = "investment") -> dict[str, Any]:
    return {
        "id": account_id,
        "account_kind": kind,
        "institution": "Synthetic Brokerage",
        "masked_label": "Synthetic ****",
        "base_currency": "USD",
        "lifecycle": "active",
    }


def _position() -> dict[str, Any]:
    return {
        "instrument_id": "20000000-0000-4000-8000-000000000001",
        "position_discriminator": "",
        "row_kind": "position",
        "units": Decimal("10.500000000000"),
        "units_state": "value",
        "price": None,
        "price_state": "unsupported",
        "market_value": AMOUNT,
        "market_value_state": "value",
        "cost_basis_total": None,
        "cost_basis_total_state": "null",
        "cost_basis_per_unit": None,
        "cost_basis_per_unit_state": "absent",
        "currency": "USD",
        "cash_equivalent": None,
        "counted_in_cash": "no",
        "acquired_date": None,
        "term": None,
        "primary_symbol": SYMBOL,
        "instrument_kind": "equity",
        "instrument_description": None,
        "analytics_support": "supported",
    }


def _balance() -> dict[str, Any]:
    return {
        "component": "cash",
        "currency": "USD",
        "amount": Decimal("0E-8"),
        "amount_state": "value",
        "sign_convention": "asset_positive",
    }


def _activity() -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "50000000-0000-4000-8000-000000000001",
        "activity_class": "dividend",
        "trade_date": date(2026, 12, 1),
        "trade_at": None,
        "time_precision": "date",
        "settle_date": None,
        "instrument_id": None,
        "revision_no": 1,
        "valid_as_of": datetime(2026, 12, 1, 0, 0, 0),
        "observed_at": datetime(2026, 12, 2, 0, 0, 0),
        "original_type": "DIV",
        "currency": "USD",
        "description": "synthetic",
    }
    for col in (
        "units",
        "price",
        "fee",
        "commission",
        "accrued_interest",
        "fx_rate",
    ):
        row[col], row[f"{col}_state"] = None, "absent"
    row["amount"], row["amount_state"] = Decimal("1.25"), "value"
    return row


class FakeSession:
    """Owner-scoped stand-in for the SQL session (same method contract)."""

    def __init__(self, store: dict[str, Any]) -> None:
        self.s = store

    def accounts(self, owner_id, after, limit):
        rows = sorted(self.s["accounts"].get(owner_id, []), key=lambda r: r["id"])
        rows = [r for r in rows if after is None or r["id"] > after]
        return rows[: limit + 1]

    def account(self, owner_id, account_id):
        for row in self.s["accounts"].get(owner_id, []):
            if row["id"] == account_id:
                return row
        return None

    def generation(self, owner_id, account_id, resource, as_of):
        return self.s["generations"].get((owner_id, account_id, resource))

    def positions(self, owner_id, snapshot_id, after, limit):
        return self.s["positions"].get((owner_id, snapshot_id), [])[: limit + 1]

    def balances(self, owner_id, snapshot_id, after, limit):
        return self.s["balances"].get((owner_id, snapshot_id), [])[: limit + 1]

    def activities_watermark(self, owner_id, account_id):
        return "1.0"

    def activities(self, owner_id, account_id, start, end, after, limit):
        return self.s["activities"].get((owner_id, account_id), [])[: limit + 1]


class FakeRepository:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    @contextmanager
    def session(self) -> Iterator[FakeSession]:
        self.store["sessions"] += 1
        if self.store["down"]:
            raise Unavailable()
        yield FakeSession(self.store)


@pytest.fixture
def store(monkeypatch) -> dict[str, Any]:
    gen = _gen(1)
    empty = _gen(2, completeness="complete_empty", row_count=0)
    data: dict[str, Any] = {
        "accounts": {
            OWNER: [
                _account(ACCOUNT),
                _account(DEPOSIT, "deposit"),
                _account(EMPTY),
                _account(NEVER),
            ],
            OTHER_OWNER: [_account(FOREIGN)],
        },
        "generations": {
            (OWNER, ACCOUNT, "positions"): gen,
            (OWNER, ACCOUNT, "balances"): gen,
            (OWNER, ACCOUNT, "activities"): gen,
            (OWNER, EMPTY, "positions"): empty,
        },
        "positions": {(OWNER, gen["snapshot_id"]): [_position()]},
        "balances": {(OWNER, gen["snapshot_id"]): [_balance()]},
        "activities": {(OWNER, ACCOUNT): [_activity()]},
        "down": False,
        "sessions": 0,
    }
    repo = FakeRepository(data)
    monkeypatch.setenv(reader.OWNER_ENV, OWNER)
    monkeypatch.setattr(
        reader, "service_factory", lambda: ReadService(repo, clock=lambda: NOW)
    )
    return data


def run(fetcher, params: dict[str, Any]):
    return asyncio.run(fetcher.fetch_data(params, {}))


# -- cache states ---------------------------------------------------------------


def test_hit_returns_decimal_rows_labelled_private_no_model(store):
    out = run(SnapTradeCachedPositionsFetcher, {"account_id": ACCOUNT})
    assert out.metadata["cache_state"] == "hit"
    assert out.metadata["privacy_classification"] == ai_privacy.PRIVATE_NO_MODEL
    assert out.metadata["source_lineage"] == ["openbb_portfolio"]
    [row] = out.result
    assert row.market_value == AMOUNT and isinstance(row.market_value, Decimal)
    assert row.price is None and row.price_state == "unsupported"
    assert row.cost_basis_total_state == "null"
    assert row.privacy_classification == ai_privacy.PRIVATE_NO_MODEL
    assert row.source_lineage == ["openbb_portfolio"]
    assert store["sessions"] == 1


def test_miss_is_null_data_not_zero_holdings(store):
    out = run(SnapTradeCachedPositionsFetcher, {"account_id": NEVER})
    assert out.metadata["cache_state"] == "miss"
    assert out.result is None
    assert out.metadata["meta"]["coverage"] is None


def test_verified_empty_is_an_empty_list_with_evidence(store):
    out = run(SnapTradeCachedPositionsFetcher, {"account_id": EMPTY})
    assert out.metadata["cache_state"] == "verified-empty"
    assert out.result == []
    assert out.metadata["meta"]["coverage"]["completeness"] == "complete_empty"


def test_unsupported_resource_for_account_kind(store):
    out = run(SnapTradeCachedPositionsFetcher, {"account_id": DEPOSIT})
    assert out.metadata["cache_state"] == "unsupported"
    assert out.result is None


@pytest.mark.parametrize(
    ("age_hours", "codes"),
    [(36, ["stale"]), (72, ["stale", "stale_escalated"])],
)
def test_stale_generation_is_served_with_warning_never_refreshed(
    store, age_hours, codes
):
    # The service clock is pinned to NOW; ages are exact shared-rule bands (#1691).
    old = _gen(1, retrieved_at=NOW - timedelta(hours=age_hours))
    store["generations"][(OWNER, ACCOUNT, "positions")] = old
    out = run(SnapTradeCachedPositionsFetcher, {"account_id": ACCOUNT})
    assert out.metadata["cache_state"] == "stale"
    assert [w["code"] for w in out.metadata["warnings"]] == codes
    assert len(out.result) == 1
    assert store["sessions"] == 1  # one local read, no second "refresh" pass


def test_db_outage_is_unavailable_and_retryable(store):
    store["down"] = True
    with pytest.raises(reader.SnapTradeCachedError) as info:
        run(SnapTradeCachedPositionsFetcher, {"account_id": ACCOUNT})
    assert info.value.cache_state == "unavailable"
    assert info.value.retryable is True
    assert info.value.code == "unavailable"


def test_foreign_account_is_not_found_without_leaking(store):
    with pytest.raises(reader.SnapTradeCachedError) as info:
        run(SnapTradeCachedPositionsFetcher, {"account_id": FOREIGN})
    assert info.value.code == "not_found"
    assert FOREIGN not in str(info.value)


def test_accounts_balances_and_activities_read_the_store(store):
    accounts = run(SnapTradeCachedAccountsFetcher, {})
    assert accounts.metadata["cache_state"] == "hit"
    assert [a.id for a in accounts.result] == [ACCOUNT, DEPOSIT, EMPTY, NEVER]
    balances = run(SnapTradeCachedBalancesFetcher, {"account_id": ACCOUNT})
    assert balances.result[0].amount == Decimal("0E-8")
    assert balances.result[0].amount_state == "value"
    acts = run(SnapTradeCachedActivitiesFetcher, {"account_id": ACCOUNT})
    assert acts.result[0].amount == Decimal("1.25")
    assert acts.result[0].fee is None and acts.result[0].fee_state == "absent"
    assert acts.result[0].trade_date == date(2026, 12, 1)


def test_pagination_cursor_round_trips(store):
    out = run(SnapTradeCachedAccountsFetcher, {"limit": 2})
    cursor = out.metadata["pagination"]["next_cursor"]
    assert cursor
    page2 = run(SnapTradeCachedAccountsFetcher, {"limit": 2, "cursor": cursor})
    assert [a.id for a in page2.result] == [EMPTY, NEVER]


# -- no live path --------------------------------------------------------------


@pytest.mark.parametrize("flag", ["live", "refresh", "provider", "upstream", "source"])
def test_bypass_flags_are_rejected_before_any_read(store, flag):
    with pytest.raises(Exception) as info:
        run(SnapTradeCachedPositionsFetcher, {"account_id": ACCOUNT, flag: True})
    assert "DB-only" in str(info.value) and "not supported" in str(info.value)
    assert store["sessions"] == 0


def test_unknown_query_parameter_is_rejected(store):
    with pytest.raises(Exception):
        run(SnapTradeCachedAccountsFetcher, {"force_sync": True})
    assert store["sessions"] == 0


def test_unconfigured_reader_is_unavailable_without_connecting(monkeypatch):
    for name in ("HOST", "PORT", "USER", "PASSWORD", "NAME"):
        monkeypatch.delenv(f"PDP_PORTFOLIO_DB_{name}", raising=False)
    monkeypatch.setenv(reader.OWNER_ENV, OWNER)
    with pytest.raises(reader.SnapTradeCachedError) as info:
        run(SnapTradeCachedAccountsFetcher, {})
    assert info.value.cache_state == "unavailable"
    assert info.value.code == "not_configured"


def test_default_factory_reads_only_the_reader_settings(monkeypatch):
    """The provider connects with ``PDP_PORTFOLIO_DB_*`` only, never DB_*/FMP."""
    seen: list[tuple[str, int, str]] = []

    def fake_connect(self):
        seen.append((self.host, self.port, self.database))
        raise ConnectionRefusedError("synthetic")

    from portfolio_utils.portfolio_db.read_api import settings

    monkeypatch.setattr(settings.ReaderSettings, "connect", fake_connect)
    env = {
        "HOST": "127.0.0.1",
        "PORT": "34018",
        "USER": "pdp_reader_test",
        "PASSWORD": "synthetic",
        "NAME": "openbb_portfolio",
    }
    for key, value in env.items():
        monkeypatch.setenv(f"PDP_PORTFOLIO_DB_{key}", value)
    monkeypatch.setenv(reader.OWNER_ENV, OWNER)
    with pytest.raises(reader.SnapTradeCachedError) as info:
        run(SnapTradeCachedAccountsFetcher, {})
    assert info.value.cache_state == "unavailable"
    assert seen == [("127.0.0.1", 34018, "openbb_portfolio")]


def test_fmp_cache_schema_is_refused_as_reader_target(monkeypatch):
    env = {
        "HOST": "127.0.0.1",
        "PORT": "34018",
        "USER": "u",
        "PASSWORD": "p",
        "NAME": "openbb_fmp_cache_test",
    }
    for key, value in env.items():
        monkeypatch.setenv(f"PDP_PORTFOLIO_DB_{key}", value)
    monkeypatch.setenv(reader.OWNER_ENV, OWNER)
    with pytest.raises(reader.SnapTradeCachedError) as info:
        run(SnapTradeCachedAccountsFetcher, {})
    assert info.value.code == "not_configured"


@pytest.mark.parametrize("owner", ["", "not-a-uuid"])
def test_missing_or_malformed_owner_is_not_configured(store, monkeypatch, owner):
    monkeypatch.setenv(reader.OWNER_ENV, owner)
    with pytest.raises(reader.SnapTradeCachedError) as info:
        run(SnapTradeCachedAccountsFetcher, {})
    assert info.value.code == "not_configured"
    assert store["sessions"] == 0


def test_provider_import_never_loads_the_worker_adapter():
    code = (
        "import sys, openbb_snaptrade_cached\n"
        "from openbb_snaptrade_cached.models import accounts, positions\n"
        "bad = [m for m in sys.modules if m == 'portfolio_utils.snaptrade'"
        " or m.startswith('portfolio_utils.snaptrade.')]\n"
        "print(bad)\n"
    )
    out = subprocess.run(  # noqa: S603  # fixed argv
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        # The provider and portfolio_utils are not installed; hand the child
        # the same import roots that tests/conftest.py gave this process.
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert out.stdout.strip().splitlines()[-1] == "[]"


# -- privacy -------------------------------------------------------------------


def test_every_read_records_private_lineage(store):
    with ai_privacy.collect_lineage() as seen:
        run(SnapTradeCachedPositionsFetcher, {"account_id": NEVER})
    assert "openbb_portfolio" in seen


def test_errors_and_logs_carry_no_financial_values(store, caplog):
    store["down"] = True
    with caplog.at_level(logging.DEBUG), pytest.raises(
        reader.SnapTradeCachedError
    ) as info:
        run(SnapTradeCachedPositionsFetcher, {"account_id": ACCOUNT})
    text = str(info.value) + caplog.text
    for canary in (SYMBOL, str(AMOUNT), ACCOUNT, OWNER):
        assert canary not in text
