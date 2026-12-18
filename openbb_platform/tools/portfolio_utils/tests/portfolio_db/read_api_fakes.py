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


# ---- #1684 (#1653 I2): as-known-at activity history -------------------------------
#
# A reference model of the in-force interval semantics (design D3, D4, 3.4,
# 3.5): raw intervals, generations, revisions, lifecycles and tombstones, and
# the reads the SQL session answers from them. The expected answers in the
# tests are written by hand from the design's worked example, never computed
# from this model, so the model and the SQL are both checked against them.


@dataclass
class History:
    """Raw activity history of one owner's chains (synthetic)."""

    intervals: list[dict[str, Any]] = field(default_factory=list)
    generations: dict[str, dict[str, Any]] = field(default_factory=dict)
    headers: list[dict[str, Any]] = field(default_factory=list)
    revisions: list[dict[str, Any]] = field(default_factory=list)
    lifecycles: dict[str, str] = field(default_factory=dict)
    tombstones: list[tuple[str, datetime]] = field(default_factory=list)


def _chain_intervals(h: History, owner, account, resource="activities"):
    return [
        i
        for i in h.intervals
        if (i["owner_id"], i["account_id"], i["resource"]) == (owner, account, resource)
    ]


def known_pick(h: History, owner, account, k):
    """Return the interval in force at ``k`` (latest start at or before k)."""
    live = [
        i
        for i in _chain_intervals(h, owner, account)
        if i["in_force_from"] <= k
        and (i["in_force_to"] is None or i["in_force_to"] > k)
    ]
    if not live:
        return None
    pick = max(live, key=lambda i: (i["in_force_from"], i["id"]))
    gid = pick["generation_id"]
    if gid is None:
        return {
            "id": None,
            "erased_generation": True,
            "in_force_from": pick["in_force_from"],
            "in_force_to": pick["in_force_to"],
        }
    gen = h.generations[gid]
    newer = sum(
        1
        for g in h.generations.values()
        if (g["owner_id"], g["account_id"], g["resource"])
        == (owner, account, "activities")
        and g["generation_no"] > gen["generation_no"]
        and g["published_at"] <= k
    )
    return {
        **generation(gen["generation_no"]),
        "id": gid,
        "snapshot_id": None,
        "completeness": None,
        "row_count": None,
        "source_kind": None,
        "retrieved_at": None,
        "source_as_of": None,
        "published_at": gen["published_at"],
        "valid_as_of": gen["published_at"],
        "newer_published": newer,
        "in_force_from": pick["in_force_from"],
        "in_force_to": pick["in_force_to"],
        "erased_generation": False,
    }


def known_horizon(h: History, owner, account, k):
    """``c(K)``, ``e(K)``, unplaced generations ``u`` and the flag ``p`` (R1)."""
    chain = _chain_intervals(h, owner, account)
    upto = [i for i in chain if i["in_force_from"] <= k]
    placed = {i["generation_id"] for i in h.intervals if i["owner_id"] == owner}
    unplaced = sum(
        1
        for gid, g in h.generations.items()
        if (g["owner_id"], g["account_id"], g["resource"])
        == (owner, account, "activities")
        and gid not in placed
    )
    written = [
        i["in_force_from"]
        for i in h.intervals
        if i["owner_id"] == owner and i["opened_by"] != "backfill"
    ]
    first = min(written) if written else None
    p = any(o == owner and (first is None or at < first) for o, at in h.tombstones)
    return {
        "intervals": len(upto),
        "erased": sum(1 for i in upto if i["generation_id"] is None),
        "unplaced": unplaced,
        "erased_before": int(p),
    }


def known_activities(  # pylint: disable=too-many-arguments
    h: History, owner, account, k, lo, hi, after, limit, flagged=False
):
    """Activities at their revision known at ``k`` (design 5.2).

    A cancelled pick is dropped unless its gap must fail the request
    (unexplained, or any gap when ``flagged``): the service refuses it.
    """
    chain = _chain_intervals(h, owner, account)
    chain_gens = {
        gid
        for gid, g in h.generations.items()
        if (g["owner_id"], g["account_id"], g["resource"])
        == (owner, account, "activities")
    }
    owned = [i for i in h.intervals if i["owner_id"] == owner]

    def known(gid):
        return any(i["generation_id"] == gid and i["in_force_from"] <= k for i in owned)

    def start(gid):
        starts = [i["in_force_from"] for i in owned if i["generation_id"] == gid]
        return min(starts) if starts else None

    erased = [i["in_force_from"] for i in chain if i["generation_id"] is None]

    def erased_in(low, high):
        if low is None or high is None:
            return False
        return any(low <= x <= high for x in erased)

    out = []
    for head in h.headers:
        if (head["owner_id"], head["account_id"]) != (owner, account):
            continue
        if not lo <= head["trade_date"] <= hi:
            continue
        revs = sorted(
            (
                r
                for r in h.revisions
                if r["owner_id"] == owner and r["activity_id"] == head["id"]
            ),
            key=lambda r: r["revision_no"],
        )
        cands = [
            r
            for r in revs
            if r["generation_id"] in chain_gens and known(r["generation_id"])
        ]
        if not cands:
            continue
        r = cands[-1]
        higher = [x for x in revs if x["revision_no"] > r["revision_no"]]
        n = higher[0] if higher else None
        gap = n is not None and n["revision_no"] > r["revision_no"] + 1
        sr = start(r["generation_id"])
        sn = start(n["generation_id"]) if n is not None else None
        if gap and erased_in(sr, None if sn is None else min(k, sn)):
            continue  # an erased revision may have been known at k (3.4)
        lifecycle = h.lifecycles.get(r["id"])
        unexplained = gap and not erased_in(sr, sn)
        if lifecycle == "cancelled" and not (gap and (unexplained or flagged)):
            continue
        out.append(
            {
                **{c: head[c] for c in head if c not in ("owner_id", "account_id")},
                **{
                    c: r[c]
                    for c in r
                    if c not in ("id", "owner_id", "activity_id", "generation_id")
                },
                "lifecycle": lifecycle,
                "revision_gap": int(gap),
                "unexplained_gap": int(unexplained),
            }
        )
    out.sort(key=lambda r: (r["trade_date"], r["id"]))
    if after is not None:
        key = (date.fromisoformat(after[0]), after[1])
        out = [r for r in out if (r["trade_date"], r["id"]) > key]
    return out[: limit + 1]


class KnownSession(FakeSession):
    """Fake session whose ``activities`` chains are read from a :class:`History`."""

    def __init__(self, store: FakeStore, history: History) -> None:
        super().__init__(store)
        self.h = history

    def generation(self, owner_id, account_id, resource, as_of):
        if resource == "activities" and as_of is not None:
            self.s.calls.append("generation:activities")
            return known_pick(self.h, owner_id, account_id, as_of)
        return super().generation(owner_id, account_id, resource, as_of)

    def activity_horizon(self, owner_id, account_id, k):
        self.s.calls.append("activity_horizon")
        return known_horizon(self.h, owner_id, account_id, k)

    def activities_known(  # pylint: disable=too-many-arguments
        self, owner_id, account_id, k, start, end, after, limit, *, flagged
    ):
        self.s.calls.append("activities_known")
        return known_activities(
            self.h,
            owner_id,
            account_id,
            k,
            start or date(1, 1, 1),
            end or date(9999, 12, 31),
            after,
            limit,
            flagged,
        )


class KnownRepository(FakeRepository):
    def __init__(self, store: FakeStore, history: History) -> None:
        super().__init__(store)
        self.history = history

    @contextmanager
    def session(self) -> Iterator[FakeSession]:
        with super().session():
            yield KnownSession(self.store, self.history)


class Chain:
    """Publisher/eraser stand-in that writes a :class:`History` (synthetic).

    ``publish`` takes the chain head's number + 1 (the surviving head, so a
    number is reused after a head erasure) and moves the interval; ``erase``
    deletes generations and their revisions, clears ``generation_id`` on their
    intervals and opens an ``erasure_restore`` interval for ``restore``.
    """

    def __init__(self, h: History, owner=OWNER, account=ACCOUNT) -> None:
        self.h, self.owner, self.account = h, owner, account
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-0000-4000-8000-{self._n:012d}"

    def _move(self, gid, gno, at, opened_by):
        for i in _chain_intervals(self.h, self.owner, self.account):
            if i["in_force_to"] is None:
                i["in_force_to"] = max(at, i["in_force_from"])
                at = max(at, i["in_force_from"])  # clamp (clock step back)
        self.h.intervals.append(
            {
                "id": len(self.h.intervals) + 1,
                "owner_id": self.owner,
                "account_id": self.account,
                "resource": "activities",
                "generation_id": gid,
                "generation_no": gno,
                "in_force_from": at,
                "in_force_to": None,
                "opened_by": opened_by,
            }
        )

    def head(self):
        nos = [
            g["generation_no"]
            for g in self.h.generations.values()
            if (g["owner_id"], g["account_id"]) == (self.owner, self.account)
        ]
        return max(nos, default=0)

    def publish(self, at, revisions, source="csv_import", stamp=None):
        """``revisions``: (activity key, revision_no, lifecycle, units)."""
        gid = self._id("50000000")
        gno = self.head() + 1
        self.h.generations[gid] = {
            "owner_id": self.owner,
            "account_id": self.account,
            "resource": "activities",
            "generation_no": gno,
            "published_at": stamp or at,
            "source": source,
        }
        for key, number, lifecycle, units in revisions:
            rid = self._id("60000000")
            self.h.revisions.append(
                known_revision(rid, self.owner, key, number, gid, units)
            )
            self.h.lifecycles[rid] = lifecycle
        self._move(gid, gno, at, "publish")
        return gid

    def erase(self, at, gids, restore):
        for gid in gids:
            del self.h.generations[gid]
            for i in self.h.intervals:
                if i["generation_id"] == gid:
                    i["generation_id"] = None
        self.h.revisions = [
            r for r in self.h.revisions if r["generation_id"] in self.h.generations
        ]
        self.h.tombstones.append((self.owner, at))
        self._move(
            restore, self.h.generations[restore]["generation_no"], at, "erasure_restore"
        )


def header(aid: str, trade_date: date, owner=OWNER, account=ACCOUNT, klass="buy"):
    return {
        "id": aid,
        "owner_id": owner,
        "account_id": account,
        "activity_class": klass,
        "trade_date": trade_date,
        "trade_at": None,
        "time_precision": "date",
        "settle_date": None,
        "instrument_id": instrument_id(1),
    }


def known_revision(rid, owner, aid, number, gid, units):
    out = {
        "id": rid,
        "owner_id": owner,
        "activity_id": aid,
        "revision_no": number,
        "generation_id": gid,
        "valid_as_of": datetime(2026, 1, 31),
        "observed_at": datetime(2026, 1, 31),
        "original_type": "BUY",
        "currency": "USD",
        "description": None,
    }
    for col in (
        "units",
        "price",
        "amount",
        "fee",
        "commission",
        "accrued_interest",
        "fx_rate",
    ):
        out[col], out[f"{col}_state"] = None, "absent"
    out["units"], out["units_state"] = Decimal(units), "value"
    return out
