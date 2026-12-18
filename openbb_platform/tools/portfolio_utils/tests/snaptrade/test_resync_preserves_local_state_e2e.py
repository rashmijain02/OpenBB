"""AT-31 (#1650): a SnapTrade resync keeps local state and sends no mutation.

End to end over the real read stack (``build_reader``, cost guard, retry), the
real ``ShadowSync`` and the in-memory mapping engine, with synthetic fixtures
only. Local owner state lives in two places:

* the mapping repository: canonical accounts, source links, append-only
  decisions and review items;
* the canonical tables that hold local labels (``accounts.masked_label``),
  notes (``account_annotations``), groupings (``portfolios.grouping_policy``,
  ``portfolio_groupings``, ``portfolio_account_assignments``) and account
  classifications. Here they are SQLite stand-ins in the same file as the
  source mirror (not the real ``openbb_portfolio`` DDL, which the live
  ``tests/snaptrade_integration/test_shadow_sync_live.py`` covers). After the
  owner's edits are in, SQLite triggers abort any write to them, so a sync that
  touched them would fail rather than pass quietly.

The transport is a GET-only guard: any other method raises before a response is
produced. It also guards the one allowlisted POST
(``create_read_only_portal_session``) when that capability is enabled; the
adapter itself refuses it while the capability is off. Every call must match the
read allowlist. Autouse isolation (a
socket block, temp HOME, a dead DB) comes from this folder's ``conftest``.
"""

# pylint: disable=redefined-outer-name,protected-access
# Test names describe the behaviour; docstrings would repeat them.
# ruff: noqa: D102, D103
from __future__ import annotations

import re
import sqlite3
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from portfolio_utils.portfolio_db.mapping import (
    CanonicalAccount,
    DiscoveredAccount,
    MappingDecision,
    MappingEngine,
    ReviewItem,
)
from portfolio_utils.snaptrade import ALLOWLIST
from portfolio_utils.snaptrade_normalize.accounts import normalize_accounts

from .isolation import load_fixture
from .test_shadow_sync import A101, A102, A103, BINDING, NOW, OWNER, World

LOCAL_TABLES = (
    "accounts",
    "account_annotations",
    "account_classifications",
    "portfolios",
    "portfolio_account_assignments",
    "portfolio_groupings",
)
_LOCAL_DDL = (
    "CREATE TABLE accounts (id TEXT PRIMARY KEY, owner_id TEXT, "
    "masked_label TEXT, lifecycle TEXT)",
    "CREATE TABLE account_annotations (id TEXT PRIMARY KEY, owner_id TEXT, "
    "account_id TEXT, note_kind TEXT, body TEXT)",
    "CREATE TABLE account_classifications (id TEXT PRIMARY KEY, owner_id TEXT, "
    "account_id TEXT, tax_type TEXT, account_subtype TEXT, source TEXT)",
    "CREATE TABLE portfolios (id TEXT PRIMARY KEY, owner_id TEXT, label TEXT, "
    "grouping_policy TEXT)",
    "CREATE TABLE portfolio_account_assignments (id TEXT PRIMARY KEY, "
    "owner_id TEXT, portfolio_id TEXT, account_id TEXT, role TEXT)",
    "CREATE TABLE portfolio_groupings (id TEXT PRIMARY KEY, owner_id TEXT, "
    "portfolio_id TEXT, kind TEXT, item_key TEXT, payload TEXT)",
)
_WRITE_TARGET = re.compile(
    r"^\s*(?:INSERT(?:\s+(?:OR\s+\w+|IGNORE))?\s+INTO|UPDATE|DELETE\s+FROM"
    r"|REPLACE\s+INTO)"
    r"\s+`?(\w+)`?",
    re.I,
)
_OP_PATTERNS = [
    (op, re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(op.path)) + "$"))
    for op in ALLOWLIST.values()
]
_ACCT_LABELS = ((0, "Retirement ****0101"), (1, "Brokerage ****0102"))


class _Key:
    """Synthetic HMAC key provider (never a real key)."""

    def ref_hmac_key(self) -> bytes:
        return b"synthetic-test-key-0123456789abcdef"


class LocalStore:
    """Local owner state beside the mirror, in the same SQLite file."""

    def __init__(self, path: str) -> None:
        self._path = path
        self.run(*[(ddl, ()) for ddl in _LOCAL_DDL])

    def run(self, *statements: tuple[str, tuple]) -> None:
        raw = sqlite3.connect(self._path)
        try:
            for sql, params in statements:
                raw.execute(sql, params)
            raw.commit()
        finally:
            raw.close()

    def freeze(self) -> None:
        """Abort any later write to a local table (the sync must never write)."""
        self.run(
            *[
                (
                    f"CREATE TRIGGER freeze_{t}_{ev.lower()} BEFORE {ev} ON {t} "
                    "BEGIN SELECT RAISE(ABORT, 'local state is frozen'); END",
                    (),
                )
                for t in LOCAL_TABLES
                for ev in ("INSERT", "UPDATE", "DELETE")
            ]
        )

    def dump(self) -> dict[str, list[tuple]]:
        raw = sqlite3.connect(self._path)
        try:
            return {
                t: sorted(raw.execute(f"SELECT * FROM {t}").fetchall())  # noqa: S608
                for t in LOCAL_TABLES
            }
        finally:
            raw.close()


class Owner:
    """What the owner has done locally; every edit is a local write."""

    def __init__(self, world: World, store: LocalStore) -> None:
        self.world, self.store = world, store

    def seed(self) -> None:
        repo = self.world.mapping
        key = f"snaptrade:{BINDING}:{A103}"
        for i, label in _ACCT_LABELS:
            repo.add_account(
                CanonicalAccount(
                    f"acct-{i}", OWNER, "hh-1", "investment", "Fidelity", label, "USD"
                )
            )
        repo.add_review_item(
            ReviewItem(
                "item-1", OWNER, key, "mapping_required", (), NOW - timedelta(days=2)
            )
        )
        repo.append_decision(
            MappingDecision(
                "dec-9", OWNER, key, "exclude", "owner",
                NOW - timedelta(days=2), None, "item-1", (),
            )
        )  # fmt: skip
        stmts = [
            (
                "INSERT INTO accounts VALUES (?,?,?,?)",
                (f"acct-{i}", OWNER, label, "active"),
            )
            for i, label in _ACCT_LABELS
        ]
        stmts += [
            ("INSERT INTO account_annotations VALUES (?,?,?,?,?)",
             ("n-1", OWNER, "acct-0", "note", "rollover pending")),
            ("INSERT INTO account_classifications VALUES (?,?,?,?,?,?)",
             ("c-1", OWNER, "acct-0", "ira", "rollover", "owner")),
            ("INSERT INTO portfolios VALUES (?,?,?,?)",
             ("p-1", OWNER, "Core", '{"by": "sleeve"}')),
            ("INSERT INTO portfolio_account_assignments VALUES (?,?,?,?,?)",
             ("a-1", OWNER, "p-1", "acct-0", "member")),
            ("INSERT INTO portfolio_groupings VALUES (?,?,?,?,?,?)",
             ("g-1", OWNER, "p-1", "sleeve", "growth", '{"weight": 0.6}')),
        ]  # fmt: skip
        self.store.run(*stmts)

    def edit(self) -> None:
        """Relabel, regroup, re-annotate and add a mapping decision."""
        self.store.run(
            ("UPDATE accounts SET masked_label=? WHERE id=?",
             ("Roth (mine) ****0101", "acct-0")),
            ("UPDATE account_annotations SET body=? WHERE id=?",
             ("rolled over 2026-12", "n-1")),
            ("UPDATE portfolios SET grouping_policy=? WHERE id=?",
             ('{"by": "region"}', "p-1")),
            ("INSERT INTO portfolio_groupings VALUES (?,?,?,?,?,?)",
             ("g-2", OWNER, "p-1", "region", "us", '{"weight": 0.4}')),
            ("UPDATE portfolio_account_assignments SET role=? WHERE id=?",
             ("reference", "a-1")),
        )  # fmt: skip
        self.world.mapping.append_decision(
            MappingDecision(
                "dec-10", OWNER, f"snaptrade:{BINDING}:{A101}", "map_existing",
                "owner", NOW - timedelta(hours=1), "acct-0", None, (),
            )
        )  # fmt: skip

    def state(self) -> tuple[dict, dict]:
        repo = self.world.mapping
        return self.store.dump(), {
            "accounts": tuple(repo.list_accounts(OWNER)),
            "links": tuple(repo.list_links(OWNER)),
            "decisions": tuple(repo.list_decisions(OWNER)),
            "review_items": tuple(repo.list_review_items(OWNER)),
        }


@pytest.fixture
def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    blocked: list[tuple[str, str]] = []
    real_send = w.transport.send

    def read_only_send(method, url, headers, body, timeout):
        if method != "GET":
            blocked.append((method, urlsplit(url).path))
            raise AssertionError(f"mutating provider call attempted: {method}")
        return real_send(method, url, headers, body, timeout)

    w.transport.send = read_only_send  # type: ignore[method-assign]
    w.blocked = blocked  # type: ignore[attr-defined]
    return w


@pytest.fixture
def owner(world: World) -> Owner:
    o = Owner(world, LocalStore(world.db.path))
    o.seed()
    return o


def _write_targets(world: World) -> set[str]:
    return {
        m.group(1) for sql, _ in world.db.statements if (m := _WRITE_TARGET.match(sql))
    }


def test_resync_keeps_local_labels_groupings_and_mappings(world, owner):
    assert world.sync.run(world.job()).outcome == "complete"
    owner.edit()
    owner.store.freeze()
    before = owner.state()
    # The provider's data moves on: positions now come back empty.
    world.transport.positions = "positions/positions_empty_complete.json"
    first_runs = len(world.db.rows("source_sync_runs"))

    report = world.sync.run(world.job())

    assert report.outcome == "complete"
    assert len(world.db.rows("source_sync_runs")) == first_runs + 1
    assert owner.state() == before
    # The edits are really there (not the seeds), so the check is not vacuous.
    dump = owner.store.dump()
    assert ("acct-0", OWNER, "Roth (mine) ****0101", "active") in dump["accounts"]
    assert any(r[4] == "rolled over 2026-12" for r in dump["account_annotations"])
    assert any("region" in r[3] for r in dump["portfolios"])
    assert len(dump["portfolio_groupings"]) == 2
    assert any(d.id == "dec-10" for d in before[1]["decisions"])


def test_resync_never_writes_local_tables_or_drops(world, owner):
    assert world.sync.run(world.job()).outcome == "complete"
    owner.edit()
    assert world.sync.run(world.job()).outcome == "complete"
    written = _write_targets(world)
    assert written, "the sync wrote nothing: the check would be vacuous"
    assert written.isdisjoint(LOCAL_TABLES)
    assert all(t.startswith("source_") for t in written)
    assert not [
        s
        for s, _ in world.db.statements
        if s.lstrip().upper().startswith(("DROP", "TRUNCATE"))
    ]


def test_rediscovery_during_resync_keeps_mapping_decisions(world, owner):
    # Rediscovery is called directly on the in-memory repository, not through
    # the sync; the resync after it shows the sync leaves that state alone.
    world.sync.run(world.job())
    owner.edit()
    owner.store.freeze()
    before = owner.state()
    engine = MappingEngine(
        world.mapping, allowed_institutions=("CANARY Brokerage (synthetic)",)
    )
    accounts = normalize_accounts(load_fixture("accounts/accounts_list.json")).accounts
    records = [
        DiscoveredAccount.from_normalized(a, binding_id=BINDING, ref_key=_Key())
        for a in accounts
    ]
    assert records, "fixture produced no discovered accounts"
    engine.discover(OWNER, records, now=NOW + timedelta(days=1))
    assert world.sync.run(world.job()).outcome == "complete"
    after = owner.state()
    assert after[0] == before[0]  # local label/grouping/note tables untouched
    for key in ("accounts", "links", "decisions"):
        assert after[1][key] == before[1][key]
    assert set(before[1]["review_items"]) <= set(after[1]["review_items"])
    # Owner-included accounts stay included; the excluded one stays excluded.
    assert engine.link_state(OWNER, f"snaptrade:{BINDING}:{A101}") == "included"
    assert engine.link_state(OWNER, f"snaptrade:{BINDING}:{A102}") == "included"
    assert engine.link_state(OWNER, f"snaptrade:{BINDING}:{A103}") == "excluded"


def test_adapter_sends_only_allowlisted_get_calls(world, owner):
    world.sync.run(world.job())
    world.sync.run(world.job())
    assert world.blocked == []
    assert world.transport.calls, "no provider call was made"
    for _method, path, _query in world.transport.calls:
        assert any(
            rx.match(path) for _op, rx in _OP_PATTERNS
        ), f"call outside the read allowlist: {path}"


def test_the_get_only_guard_refuses_a_mutating_call(world):
    with pytest.raises(AssertionError):
        world.transport.send(
            "POST", "https://api.snaptrade.com/api/v1/accounts", {}, b"{}", 5.0
        )
    assert world.blocked == [("POST", "/api/v1/accounts")]
