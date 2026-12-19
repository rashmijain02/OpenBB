"""#1770: canonical positions-history route of the read API.

``GET /api/v1/portfolio/positions/history`` serves the series of the widget
reader (``openbb_portfolio.canonical.history``, #1729) for the token's owner.
The fake below holds the raw rows the SQL reads (generations, snapshots,
position rows, in-force intervals) and moves them the way the publisher, the
owner rollback (#1640) and the eraser (#1580/#1658) do; the expected series
in each test is written by hand. Synthetic values only.
"""

# ruff: noqa: D101, D102, D103, D401, S105, S106
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.portfolio_db.read_api import history as hist
from portfolio_utils.portfolio_db.read_api.errors import Unavailable
from portfolio_utils.portfolio_db.read_api.repository import QUERIES
from portfolio_utils.portfolio_db.read_api.router import (
    API_PREFIX,
    OWNER_ENV,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    create_app,
)
from portfolio_utils.portfolio_db.read_api.service import ReadService
from portfolio_utils.portfolio_db.read_api.settings import ENV_PREFIX

OWNER = "00000000-0000-4000-8000-000000000001"
OTHER_OWNER = "00000000-0000-4000-8000-000000000002"
ACCT_A = "10000000-0000-4000-8000-00000000000a"
ACCT_B = "10000000-0000-4000-8000-00000000000b"
ACCT_X = "10000000-0000-4000-8000-0000000000ee"  # excluded lifecycle
ACCT_CASH = "10000000-0000-4000-8000-00000000000c"  # balances only
NOW = datetime(2026, 12, 17, 18, 0, 0)
TOKEN = "synthetic-test-token-1770"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
URL = f"{API_PREFIX}/portfolio/positions/history"
CANARY_VALUE = "987654.321"


def at(day: int, hour: int = 20) -> datetime:
    """A naive-UTC instant of Dec ``day`` 2026 (20:00 UTC is 15:00 New York)."""
    return datetime(2026, 12, day, hour, 0, 0)


def lot(n: int, value: str, cost: str, ccy: str = "USD") -> dict[str, Any]:
    return {
        "instrument_id": f"20000000-0000-4000-8000-{n:012d}",
        "position_discriminator": "",
        "market_value": Decimal(value),
        "market_value_state": "value",
        "cost_basis_total": Decimal(cost),
        "cost_basis_total_state": "value",
        "currency": ccy,
    }


@dataclass
class World:
    """Raw canonical rows plus the writers' moves (publish, rollback, erase)."""

    owners: dict[str, str] = field(default_factory=dict)
    accounts: dict[str, tuple[str, str]] = field(default_factory=dict)
    gens: dict[str, dict[str, Any]] = field(default_factory=dict)
    lots: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    intervals: list[dict[str, Any]] = field(default_factory=list)
    clock: int = 0
    down: bool = False

    def _tick(self) -> datetime:
        self.clock += 1
        return datetime(2026, 12, 17, 9, 0, self.clock)

    def account(self, aid: str, owner: str = OWNER, lifecycle: str = "active"):
        self.owners.setdefault(owner, "active")
        self.accounts[aid] = (owner, lifecycle)

    def _chain(self, aid: str, resource: str) -> list[dict[str, Any]]:
        return [
            g for g in self.gens.values() if (g["account"], g["res"]) == (aid, resource)
        ]

    def _open(self, gid: str | None, aid: str, no: int, by: str) -> None:
        owner = self.accounts[aid][0]
        start = self._tick()
        for i in self.intervals:
            if i["account"] == aid and i["to"] is None:
                i["to"] = start
        self.intervals.append(
            {
                "id": len(self.intervals) + 1,
                "owner": owner,
                "account": aid,
                "gid": gid,
                "no": no,
                "from": start,
                "to": None,
                "by": by,
            }
        )

    def _make_effective(self, gid: str) -> None:
        gen = self.gens[gid]
        for other in self._chain(gen["account"], gen["res"]):
            if other["effective"] and other["id"] != gid:
                other["effective"], other["superseded_at"] = False, self._tick()
        gen["effective"], gen["superseded_at"] = True, None

    def publish(self, aid, valid, lots, completeness="complete", res="positions"):
        no = 1 + max((g["no"] for g in self._chain(aid, res)), default=0)
        gid = f"30000000-0000-4000-8000-{len(self.gens) + 1:012d}"
        self.gens[gid] = {
            "id": gid,
            "owner": self.accounts[aid][0],
            "account": aid,
            "res": res,
            "no": no,
            "valid": valid,
            "completeness": completeness,
            "effective": False,
            "superseded_at": None,
        }
        self.lots[gid] = list(lots)
        self._make_effective(gid)
        if res == "positions":
            self._open(gid, aid, no, "publish")
        return gid

    def rollback(self, to: str) -> None:
        self._make_effective(to)
        self._open(to, self.gens[to]["account"], self.gens[to]["no"], "rollback")

    def erase(self, gid: str) -> None:
        """FS-039: delete the generation and its rows, keep its interval bounds
        (no id, number kept) and restore the generation in force before it.
        """
        gen = self.gens.pop(gid)
        self.lots.pop(gid)
        chain = [i for i in self.intervals if i["account"] == gen["account"]]
        last = max(i["id"] for i in chain if i["gid"] == gid)
        before = [i for i in chain if i["id"] < last and i["gid"] not in (None, gid)]
        for i in chain:
            if i["gid"] == gid:
                i["gid"] = None
        if gen["effective"] and before:
            back = before[-1]["gid"]
            self._make_effective(back)
            self._open(back, gen["account"], self.gens[back]["no"], "erasure_restore")


ACTIVE_OWNER = (
    "JOIN owners o ON o.owner_id = %s AND o.id = g.owner_id AND o.status = 'active'"
)


class WorldSession:
    """Answers the three #1770 reads as their SQL does (owner, lifecycle)."""

    def __init__(self, w: World) -> None:
        self.w = w

    def _visible(self, gen, owner, res, query) -> bool:
        acct_owner, lifecycle = self.w.accounts[gen["account"]]
        active = self.w.owners.get(owner) == "active"
        return (
            gen["owner"] == owner == acct_owner
            and (active or ACTIVE_OWNER not in QUERIES[query])
            and lifecycle != "excluded"
            and gen["res"] == res
        )

    def positions_history(self, owner_id):
        out = []
        for gen in sorted(self.w.gens.values(), key=lambda g: g["id"]):
            if not self._visible(gen, owner_id, "positions", "positions_history"):
                continue
            if not (gen["effective"] or gen["superseded_at"] is not None):
                continue
            base = {
                "generation_id": gen["id"],
                "account_id": gen["account"],
                "generation_no": gen["no"],
                "valid_as_of": gen["valid"],
                "completeness": gen["completeness"],
            }
            empty = dict.fromkeys(
                (
                    "instrument_id",
                    "market_value",
                    "market_value_state",
                    "cost_basis_total",
                    "cost_basis_total_state",
                    "currency",
                ),
            )
            rows = self.w.lots[gen["id"]] or [empty]
            out += [{**base, **{k: r[k] for k in empty}} for r in rows]
        return out

    def positions_intervals(self, owner_id):
        return [
            (i["account"], i["id"], i["gid"], i["no"], i["from"])
            for i in self.w.intervals
            if i["owner"] == owner_id
        ]

    def balances_effective(self, owner_id):
        return [
            {"account_id": g["account"], "valid_as_of": g["valid"]}
            for g in self.w.gens.values()
            if self._visible(g, owner_id, "balances", "balances_effective")
            and g["effective"]
        ]


class WorldRepository:
    def __init__(self, w: World) -> None:
        self.w = w

    @contextmanager
    def session(self):
        if self.w.down:
            raise Unavailable()
        yield WorldSession(self.w)


def service(w: World) -> ReadService:
    return ReadService(WorldRepository(w), clock=lambda: NOW)


@pytest.fixture
def world() -> World:
    w = World()
    for aid in (ACCT_A, ACCT_B, ACCT_CASH):
        w.account(aid)
    w.account(ACCT_X, lifecycle="excluded")
    w.account("10000000-0000-4000-8000-0000000000ff", owner=OTHER_OWNER)
    return w


@pytest.fixture
def client_for(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, OWNER)

    def make(w: World) -> TestClient:
        return TestClient(create_app(service=service(w)))

    return make


def totals(point: dict[str, Any]) -> tuple:
    return tuple(
        None if point[k] is None else Decimal(point[k])
        for k in ("total_current_value", "total_cost_basis", "total_gain_loss")
    )


# -- the series ----------------------------------------------------------------------


def test_series_over_superseded_generations_with_exact_totals(world, client_for):
    g1 = world.publish(
        ACCT_A, at(1), [lot(1, "1000.50", "900.25"), lot(2, "250", "300")]
    )
    gb = world.publish(ACCT_B, at(2), [lot(3, "50.10", "40")])
    g2 = world.publish(ACCT_A, at(3), [lot(1, "1100", "1000")])
    world.publish(ACCT_X, at(2), [lot(9, "5", "5")])  # excluded account
    other = world.publish(
        "10000000-0000-4000-8000-0000000000ff", at(2), [lot(8, "7", "7")]
    )

    res = client_for(world).get(URL, headers=AUTH)

    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    body = res.json()
    days = [p["snapshot_date"] for p in body["data"]]
    assert days == ["2026-12-01", "2026-12-02", "2026-12-03"]
    p1, p2, p3 = body["data"]
    # Dec 1: account B has no generation yet, so the point is partial
    assert (p1["accounts"], p1["lots"], p1["stocks"], p1["cache_state"]) == (
        1,
        2,
        2,
        "partial",
    )
    assert totals(p1) == (Decimal("1250.50"), Decimal("1200.25"), Decimal("50.25"))
    assert p1["generation_ids"] == [g1] and p1["generation_nos"] == [1]
    assert (p2["accounts"], p2["cache_state"]) == (2, "hit")
    assert totals(p2) == (Decimal("1300.60"), Decimal("1240.25"), Decimal("60.35"))
    assert p2["generation_ids"] == sorted([g1, gb])
    assert totals(p3) == (Decimal("1150.10"), Decimal("1040"), Decimal("110.10"))
    assert p3["generation_ids"] == sorted([g2, gb])
    assert isinstance(p3["total_current_value"], str)  # exact decimal text
    assert body["cache_state"] == "partial"
    meta = body["meta"]
    assert meta["resource"] == "positions_history"
    assert meta["privacy_classification"] == "private_no_model"
    assert (meta["as_of"], meta["points"], meta["rolled_back_excluded"]) == (
        "2026-12-03",
        3,
        0,
    )
    assert other not in json.dumps(
        body
    ) and "10000000-0000-4000-8000-0000000000ee" not in json.dumps(body)


def test_unknown_value_mixed_currency_and_unverified_are_never_complete(world):
    w = world
    w.publish(
        ACCT_A,
        at(1),
        [
            lot(1, "10", "8"),
            {**lot(2, "0", "1"), "market_value": None, "market_value_state": "null"},
        ],
    )
    w.publish(
        ACCT_B, at(1), [lot(3, "5", "4", "EUR")], completeness="legacy_unverified"
    )
    w.publish(ACCT_B, at(2), [lot(3, "5", "4")], completeness="partial")
    (p1, p2) = service(w).positions_history(OWNER)["data"]
    assert p1["cache_state"] == "mixed_currency" and totals(p1) == (None, None, None)
    # Dec 2: an unknown market value is unknown, never 0; cost is still exact
    assert p2["cache_state"] == "partial"
    assert totals(p2) == (None, Decimal("13"), None)


def test_balances_only_account_keeps_every_point_partial(world):
    world.publish(ACCT_A, at(1), [lot(1, "10", "8")])
    world.publish(ACCT_CASH, at(1), [], res="balances")
    env = service(world).positions_history(OWNER)
    assert [p["cache_state"] for p in env["data"]] == ["partial"]
    assert env["meta"]["accounts"] == 2


def test_no_generation_is_a_miss_with_null_data_not_an_empty_list(world):
    env = service(world).positions_history(OWNER)
    assert (env["data"], env["cache_state"]) == (None, "miss")


# -- #1659 rolled-away and #1658 erasure ----------------------------------------------


def test_rolled_away_generation_feeds_no_point_and_is_only_counted(world, client_for):
    g1 = world.publish(ACCT_A, at(1), [lot(1, "100", "90")])
    g2 = world.publish(ACCT_A, at(2), [lot(1, "200", "90")])
    g3 = world.publish(ACCT_A, at(3), [lot(1, "300", "90")])
    world.rollback(g2)  # the owner rolled back from g3

    body = client_for(world).get(URL, headers=AUTH).json()

    assert [p["generation_ids"] for p in body["data"]] == [[g1], [g2]]
    assert body["meta"]["rolled_back_excluded"] == 1
    assert g3 not in json.dumps(body)  # counted, never named


def test_generation_put_back_in_force_is_shown_again(world):
    g1 = world.publish(ACCT_A, at(1), [lot(1, "100", "90")])
    g2 = world.publish(ACCT_A, at(2), [lot(1, "200", "90")])
    world.rollback(g1)
    world.rollback(g2)  # put back
    env = service(world).positions_history(OWNER)
    assert [p["generation_ids"] for p in env["data"]] == [[g1], [g2]]
    assert env["meta"]["rolled_back_excluded"] == 0


def test_canary_erased_generation_never_appears(world, client_for):
    """FS-039/#1658: after erasure nothing of the erased generation is served;
    the restored predecessor (the owner's rollback target) is, and the
    generation the owner rolled away from stays out.
    """
    g1 = world.publish(ACCT_A, at(1), [lot(1, "100", "90")])
    g2 = world.publish(ACCT_A, at(2), [lot(1, "200", "90")])
    world.rollback(g1)  # the owner rolled back from g2
    g3 = world.publish(ACCT_A, at(3), [lot(5, CANARY_VALUE, "1")])  # SnapTrade
    before = client_for(world).get(URL, headers=AUTH).json()
    assert CANARY_VALUE in json.dumps(before)  # the canary is live before erasure

    world.erase(g3)
    body = client_for(world).get(URL, headers=AUTH).json()

    text = json.dumps(body)
    assert g3 not in text and CANARY_VALUE not in text
    assert [p["generation_ids"] for p in body["data"]] == [[g1]]
    assert body["meta"]["generation_ids"] == [g1]
    assert body["meta"]["rolled_back_excluded"] == 1  # g2, by count only
    assert g2 not in text


def test_rollback_stays_in_force_across_an_erased_interval(world, client_for):
    """The erased rollback target keeps its (lower) number in the chain, so the
    generation the owner rolled back from stays out after the erasure.
    """
    g1 = world.publish(ACCT_A, at(1), [lot(1, "100", "90")])
    g2 = world.publish(ACCT_A, at(2), [lot(1, CANARY_VALUE, "90")])
    g3 = world.publish(ACCT_A, at(3), [lot(1, "300", "90")])
    world.rollback(g2)  # the owner rolled back from g3
    g4 = world.publish(ACCT_A, at(4), [lot(1, "400", "90")])
    world.erase(g2)

    body = client_for(world).get(URL, headers=AUTH).json()

    text = json.dumps(body)
    assert [p["generation_ids"] for p in body["data"]] == [[g1], [g4]]
    assert body["meta"]["rolled_back_excluded"] == 1
    assert g2 not in text and g3 not in text and CANARY_VALUE not in text


def test_rolled_away_matches_the_widget_reader_on_erased_chains():
    """One definition of #1659 (#1729): same answer as ``canonical.rolled_away``."""
    canonical = pytest.importorskip("openbb_portfolio.canonical")
    a, b = "acct-a", "acct-b"
    rows = [
        (a, 1, "g1", 1, at(1)),
        (a, 2, "g2", 2, at(2)),
        (a, 3, "g3", 3, at(3)),
        (a, 4, None, 2, at(4)),  # rollback to g2, g2 erased since (number kept)
        (a, 5, "g3", 3, at(5)),  # #1658 restore of the generation before it
        (b, 6, "h1", 1, at(1)),
        (b, 7, "h2", 2, at(2)),
        (b, 8, "h1", 1, at(3)),
        (b, 9, None, 3, at(4)),
        (b, 10, "h1", 1, at(5)),
    ]
    assert hist.rolled_away(rows) == canonical.rolled_away(rows) == {"h2"}


def test_series_matches_the_widget_reader_point_for_point(world, monkeypatch):
    """Same points as ``canonical.history`` over the same rows (#1729)."""
    canonical = pytest.importorskip("openbb_portfolio.canonical")
    w = world
    g1 = w.publish(ACCT_A, at(1), [lot(1, "1000.50", "900.25"), lot(2, "250", "300")])
    w.publish(ACCT_B, at(2), [lot(3, "50.10", "40")], completeness="partial")
    g3 = w.publish(ACCT_A, at(3), [lot(1, "1100", "1000")])
    w.publish(ACCT_A, at(4), [lot(1, "1", "1")])
    w.rollback(g3)
    w.erase(g1)
    session = WorldSession(w)
    widget_rows = [
        (
            r["generation_id"],
            r["account_id"],
            r["generation_no"],
            r["valid_as_of"],
            r["completeness"],
            f"label-{r['account_id'][-1]}",
            r["instrument_id"],
            r["market_value"],
            r["market_value_state"],
            r["cost_basis_total"],
            r["cost_basis_total_state"],
            r["currency"],
        )
        for r in session.positions_history(OWNER)
    ]

    class Got:  # pylint: disable=too-few-public-methods
        class provenance:  # noqa: N801  # pylint: disable=invalid-name
            cache_state, source, coverage = "hit", "openbb_portfolio", ()

    class Source:  # pylint: disable=too-few-public-methods
        def read_with(self, _at, _sql):
            return Got(), [widget_rows, session.positions_intervals(OWNER)]

    monkeypatch.setattr(canonical, "_source", lambda env: Source())
    monkeypatch.setattr(canonical, "_today", lambda: "2026-12-17")
    expected, _lineage = canonical.history()
    got = service(w).positions_history(OWNER)["data"]
    assert len(got) == len(expected) == 2
    for mine, theirs in zip(got, expected):
        assert mine["snapshot_date"] == theirs["snapshot_date"]
        assert [mine[k] for k in ("lots", "stocks", "accounts", "cache_state")] == [
            theirs[k] for k in ("lots", "stocks", "accounts", "cache_state")
        ]
        assert ", ".join(mine["generation_ids"]) == theirs["generation_ids"]
        for key in ("total_cost_basis", "total_current_value", "total_gain_loss"):
            assert float(mine[key]) == pytest.approx(theirs[key])


# -- token gate, owner scope, fail closed ---------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_bad_token_is_401_without_data(world, client_for, headers):
    world.publish(ACCT_A, at(1), [lot(1, CANARY_VALUE, "1")])
    res = client_for(world).get(URL, headers=headers)
    assert res.status_code == 401 and res.json()["data"] is None
    assert CANARY_VALUE not in res.text


def test_owner_comes_from_the_token_binding_never_the_request(
    world, client_for, monkeypatch
):
    world.publish(
        "10000000-0000-4000-8000-0000000000ff", at(1), [lot(1, CANARY_VALUE, "1")]
    )
    client = client_for(world)
    res = client.get(URL, headers=AUTH, params={"owner_id": OTHER_OWNER})
    assert res.json()["cache_state"] == "miss" and CANARY_VALUE not in res.text
    monkeypatch.setenv(OWNER_ENV, OTHER_OWNER)
    assert CANARY_VALUE in client.get(URL, headers=AUTH).text


def test_inactive_owner_reads_nothing(world):
    world.publish(ACCT_A, at(1), [lot(1, "1", "1")])
    world.owners[OWNER] = "erased"
    assert service(world).positions_history(OWNER)["cache_state"] == "miss"


def test_inactive_owner_balances_only_account_reveals_nothing(world):
    world.publish(ACCT_A, at(1), [], res="balances")
    world.owners[OWNER] = "erased"
    body = service(world).positions_history(OWNER)
    assert body["cache_state"] == "miss" and body["data"] is None
    assert body["meta"]["accounts"] == 0


@pytest.mark.parametrize("param", ["live", "refresh", "provider"])
def test_live_or_refresh_is_refused(world, client_for, param):
    res = client_for(world).get(URL, headers=AUTH, params={param: "1"})
    assert res.status_code == 400


def test_store_down_is_503_unavailable_never_empty(world, client_for):
    world.down = True
    res = client_for(world).get(URL, headers=AUTH)
    assert res.status_code == 503 and res.headers["retry-after"] == "30"
    assert res.json()["errors"][0]["code"] == "unavailable"


def test_incomplete_db_settings_fail_closed_503(monkeypatch):
    """Token and owner set, ``PDP_PORTFOLIO_DB_*`` incomplete: 503, no connect."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.delenv(TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(OWNER_ENV, OWNER)
    for name in ("HOST", "PORT", "USER", "PASSWORD", "NAME"):
        monkeypatch.delenv(ENV_PREFIX + name, raising=False)
    monkeypatch.setenv(ENV_PREFIX + "HOST", "127.0.0.1")
    monkeypatch.setenv(ENV_PREFIX + "PORT", "1")
    with TestClient(create_app()) as client:
        res = client.get(URL, headers=AUTH)
    assert res.status_code == 503 and res.headers["retry-after"] == "30"
    body = res.json()
    assert body["data"] is None and body["errors"][0]["code"] == "not_configured"
    assert "127.0.0.1" not in res.text


@pytest.mark.parametrize("unset", [TOKEN_ENV, OWNER_ENV])
def test_missing_token_or_owner_setting_fails_closed_503(
    world, client_for, monkeypatch, unset
):
    world.publish(ACCT_A, at(1), [lot(1, CANARY_VALUE, "1")])
    client = client_for(world)
    monkeypatch.delenv(unset)
    res = client.get(URL, headers=AUTH)
    assert (
        res.status_code == 503 and res.json()["errors"][0]["code"] == "not_configured"
    )
    assert CANARY_VALUE not in res.text


def test_history_sql_reads_accepted_positions_of_the_active_owner_only():
    sql = QUERIES["positions_history"]
    assert "o.status = 'active'" in sql and "a.lifecycle <> 'excluded'" in sql
    assert "g.resource = 'positions'" in sql
    assert "(g.effective_marker = 1 OR g.superseded_at IS NOT NULL)" in sql
    assert "i.resource = 'positions'" in QUERIES["positions_intervals"]


def test_loud_empty_when_rows_yield_no_point(world, caplog, monkeypatch):
    world.publish(ACCT_A, at(1), [lot(1, "1", "1")])
    monkeypatch.setattr(hist, "rolled_away", lambda rows: {g for g in world.gens})
    with caplog.at_level(logging.WARNING):
        env = service(world).positions_history(OWNER)
    assert env["cache_state"] == "miss"
    assert any(
        "0 points from 1 generation row" in r.getMessage() for r in caplog.records
    )
