"""In-memory stand-in for the canonical read repository (#1560, FS-019).

Synthetic values only. The fake honours the same contract as the SQL session:
every lookup is filtered on ``owner_id``, pages are keyset ordered and
``limit`` rows plus one are never exceeded.
"""

# ruff: noqa: D101, D102, D103
# pylint: disable=missing-function-docstring

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

OWNER = "00000000-0000-4000-8000-000000000001"
OTHER_OWNER = "00000000-0000-4000-8000-000000000002"
ACCOUNT = "10000000-0000-4000-8000-000000000001"
DEPOSIT_ACCOUNT = "10000000-0000-4000-8000-000000000002"
OTHER_ACCOUNT = "10000000-0000-4000-8000-000000000003"
UNKNOWN_ACCOUNT = "10000000-0000-4000-8000-0000000000ff"
NOW = datetime(2026, 12, 17, 12, 0, 0)


def instrument_id(n: int) -> str:
    return f"20000000-0000-4000-8000-{n:012d}"


def position(n: int, **kw: Any) -> dict[str, Any]:
    row = {
        "instrument_id": instrument_id(n),
        "position_discriminator": "",
        "row_kind": "position",
        "units": Decimal("10.500000000000"),
        "units_state": "value",
        "price": None,
        "price_state": "unsupported",
        "market_value": Decimal("0E-8"),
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
        "primary_symbol": f"SYN{n}",
        "instrument_kind": "equity",
        "instrument_description": None,
        "analytics_support": "supported",
    }
    row.update(kw)
    return row


def generation(n: int, **kw: Any) -> dict[str, Any]:
    row = {
        "id": f"30000000-0000-4000-8000-{n:012d}",
        "generation_no": n,
        "snapshot_id": f"40000000-0000-4000-8000-{n:012d}",
        "valid_as_of": datetime(2026, 12, 17, 7, 0, 0),
        "published_at": datetime(2026, 12, 17, 8, 0, 0),
        "superseded_at": None,
        "completeness": "complete",
        "row_count": 3,
        "source_kind": "snaptrade",
        "retrieved_at": datetime(2026, 12, 17, 7, 30, 0),
        "source_as_of": datetime(2026, 12, 17, 7, 0, 0),
    }
    row.update(kw)
    return row


@dataclass
class FakeStore:
    """Rows keyed by owner; ``down`` simulates an unreachable MySQL."""

    accounts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    generations: dict[tuple[str, str, str], dict[str, Any]] = field(
        default_factory=dict
    )
    history: dict[tuple[str, str, str], list[dict[str, Any]]] = field(
        default_factory=dict
    )
    positions: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    balances: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    activities: dict[tuple[str, str], list[dict[str, Any]]] = field(
        default_factory=dict
    )
    down: bool = False
    calls: list[str] = field(default_factory=list)


class FakeSession:
    def __init__(self, store: FakeStore) -> None:
        self.s = store

    def accounts(self, owner_id: str, after: str | None, limit: int):
        self.s.calls.append("accounts")
        rows = sorted(self.s.accounts.get(owner_id, []), key=lambda r: r["id"])
        rows = [r for r in rows if r["lifecycle"] != "excluded"]
        if after is not None:
            rows = [r for r in rows if r["id"] > after]
        return rows[: limit + 1]

    def account(self, owner_id: str, account_id: str):
        self.s.calls.append("account")
        for row in self.s.accounts.get(owner_id, []):
            if row["id"] == account_id and row["lifecycle"] != "excluded":
                return row
        return None

    def generation(self, owner_id, account_id, resource, as_of):
        self.s.calls.append(f"generation:{resource}")
        key = (owner_id, account_id, resource)
        if as_of is None:
            return self.s.generations.get(key)
        for gen in sorted(
            self.s.history.get(key, []), key=lambda g: -g["generation_no"]
        ):
            if gen["published_at"] <= as_of and (
                gen["superseded_at"] is None or gen["superseded_at"] > as_of
            ):
                return gen
        return None

    def _page(self, rows, keyf, after, limit):
        rows = sorted(rows, key=keyf)
        if after is not None:
            rows = [r for r in rows if keyf(r) > tuple(after)]
        return rows[: limit + 1]

    def positions(self, owner_id, snapshot_id, after, limit):
        self.s.calls.append("positions")
        rows = self.s.positions.get((owner_id, snapshot_id), [])
        return self._page(
            rows,
            lambda r: (r["instrument_id"], r["position_discriminator"]),
            after,
            limit,
        )

    def balances(self, owner_id, snapshot_id, after, limit):
        self.s.calls.append("balances")
        rows = self.s.balances.get((owner_id, snapshot_id), [])
        return self._page(rows, lambda r: (r["component"], r["currency"]), after, limit)

    def activities_watermark(self, owner_id, account_id):
        rows = self.s.activities.get((owner_id, account_id), [])
        return str(sorted((r["id"], r["revision_no"]) for r in rows))

    def activities(self, owner_id, account_id, start, end, after, limit):
        self.s.calls.append("activities")
        rows = [
            r
            for r in self.s.activities.get((owner_id, account_id), [])
            if (start is None or r["trade_date"] >= start)
            and (end is None or r["trade_date"] <= end)
        ]
        if after is not None:
            after = (date.fromisoformat(after[0]), after[1])
        return self._page(rows, lambda r: (r["trade_date"], r["id"]), after, limit)


class FakeRepository:
    def __init__(self, store: FakeStore) -> None:
        self.store = store

    @contextmanager
    def session(self) -> Iterator[FakeSession]:
        # pylint: disable=import-outside-toplevel
        from portfolio_utils.portfolio_db.read_api.errors import Unavailable

        if self.store.down:
            raise Unavailable()
        yield FakeSession(self.store)


def account_row(account_id: str, kind: str = "investment", **kw: Any):
    row = {
        "id": account_id,
        "account_kind": kind,
        "institution": "Synthetic Brokerage",
        "masked_label": "Synthetic ****",
        "base_currency": "USD",
        "lifecycle": "active",
    }
    row.update(kw)
    return row


def seeded_store() -> FakeStore:
    """One investment and one deposit account for OWNER, one for OTHER_OWNER."""
    store = FakeStore()
    store.accounts[OWNER] = [
        account_row(ACCOUNT),
        account_row(DEPOSIT_ACCOUNT, "deposit"),
    ]
    store.accounts[OTHER_OWNER] = [account_row(OTHER_ACCOUNT)]
    gen = generation(1)
    store.generations[(OWNER, ACCOUNT, "positions")] = gen
    store.positions[(OWNER, gen["snapshot_id"])] = [position(n) for n in (3, 1, 2)]
    other = generation(9)
    store.generations[(OTHER_OWNER, OTHER_ACCOUNT, "positions")] = other
    store.positions[(OTHER_OWNER, other["snapshot_id"])] = [position(7)]
    return store
