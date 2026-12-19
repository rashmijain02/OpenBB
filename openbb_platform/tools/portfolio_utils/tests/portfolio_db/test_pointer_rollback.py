"""Owner-approved pointer rollback, offline unit tests (#1640, PRD 21 step 3).

An in-memory store dispatches on the module's named SQL constants (and the
publisher's erasure-fence constants) and honours begin/commit/rollback. The
live behaviour (InnoDB locks, grants, triggers, the publishers' fences after a
rollback) is in ``test_pointer_rollback_live.py``. Synthetic data only.
"""

# ruff: noqa: D101, D102, D103, D107, S101
# pylint: disable=redefined-outer-name,missing-function-docstring

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

import pytest
from portfolio_utils.portfolio_db import (
    connector_control as cc,
    erasure_ledger as el,
    intervals as iv,
)
from portfolio_utils.portfolio_db.publish import (
    pointer_rollback as pr,
    snapshots as sp,
)

from . import interval_fakes

OWNER = "0000000a-0000-4000-8000-000000000001"
OTHER_OWNER = "0000000a-0000-4000-8000-0000000000ff"
ACCOUNT = "0000000b-0000-4000-8000-000000000002"
OTHER_ACCOUNT = "0000000b-0000-4000-8000-000000000003"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
REASON = "synthetic: SnapTrade batch disputed, back to the CSV import"


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


@dataclass
class State:
    generations: dict[str, dict[str, Any]] = field(default_factory=dict)
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    rollbacks: list[dict[str, Any]] = field(default_factory=list)
    tombstones: list[tuple[str, str]] = field(default_factory=list)
    binding_ids: list[str] = field(default_factory=lambda: ["bind-1"])
    ledger_anchor: tuple | None = None  # #1637: no erasure committed yet
    # PRD 21 steps 1-2 done by default: the connector is paused
    connector_states: list[str] = field(default_factory=lambda: ["paused"])
    link_kinds: list[str] = field(default_factory=lambda: ["snaptrade"])
    intervals: list[dict[str, Any]] = field(default_factory=list)  # #1643


class Cursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self._rows: list[tuple] = []
        self.rowcount = 0

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def _chain(self, owner, account, resource):
        return [
            g
            for g in self.conn.work.generations.values()
            if (g["owner_id"], g["account_id"], g["resource"])
            == (owner, account, resource)
        ]

    def execute(self, sql: str, params: Any = None) -> None:  # noqa: PLR0912
        conn, s = self.conn, self.conn.work
        conn.log.append(sql)
        self._rows, self.rowcount = [], 0
        if interval_fakes.handle(s, self, sql, params):  # #1643
            return
        if sql == pr.SQL_DATABASE:
            self._rows = [(conn.database,)]
        elif sql == sp.SQL_SQL_MODE:
            self._rows = [("STRICT_TRANS_TABLES",)]
        elif sql == pr.SQL_ISOLATION:
            pass
        elif sql == pr.SQL_LOCK_CHAIN:
            chain = sorted(self._chain(*params), key=lambda g: -g["generation_no"])
            self._rows = [
                (g["id"], g["generation_no"], g["effective_marker"], None, None)
                for g in chain[:1]
            ]
        elif sql == pr.SQL_LOCK_EFFECTIVE:
            self._rows = [
                (g["id"], g["generation_no"])
                for g in self._chain(*params)
                if g["effective_marker"] == 1
            ]
        elif sql == pr.SQL_LOCK_TARGET:
            owner, gid = params
            g = s.generations.get(gid)
            if g and g["owner_id"] == owner:
                self._rows = [
                    (
                        g["id"],
                        g["account_id"],
                        g["resource"],
                        g["generation_no"],
                        g["receipt_id"],
                        g["superseded_at"],
                    )
                ]
        elif sql == pr.SQL_TARGET_RECEIPT:
            owner, rid = params
            r = s.receipts.get(rid)
            if r and r["owner_id"] == owner:
                self._rows = [(r["source_kind"], r["status"], r["approval_ref"])]
        elif sql == pr.SQL_APPROVAL:
            owner, did = params
            d = s.decisions.get(did)
            if d and d["owner_id"] == owner:
                self._rows = [(d["outcome"], d["candidate_ref"])]
        elif sql == pr.SQL_REF_DECISIONS:
            owner, ref = params
            self._rows = sorted(
                (k, d["outcome"], d["decided_by"], "none")
                for k, d in s.decisions.items()
                if d["owner_id"] == owner and d["candidate_ref"] == ref
            )
        elif sql == pr.SQL_NEWER_SOURCES:
            owner, account, resource, from_no = params
            self._rows = [
                (k,)
                for k in {
                    s.receipts[g["receipt_id"]]["source_kind"]
                    for g in self._chain(owner, account, resource)
                    if g["generation_no"] >= from_no
                }
            ]
        elif sql == sp.SQL_CONNECTOR_STATES:
            self._rows = [(x,) for x in s.connector_states]
        elif sql == sp.SQL_SOURCE_LINK_KINDS:
            self._rows = [(x,) for x in s.link_kinds]
        elif sql == sp.SQL_TOMBSTONES:
            self._rows = list(s.tombstones)
        elif sql == sp.SQL_LEDGER_ANCHOR:
            self._rows = [s.ledger_anchor] if s.ledger_anchor else []
        elif sql == sp.SQL_BINDING_IDS:
            self._rows = [(b,) for b in s.binding_ids]
        elif sql == pr.SQL_UNSET_CURRENT:
            when, owner, gid = params
            g = s.generations.get(gid)
            if g and g["owner_id"] == owner and g["effective_marker"] == 1:
                g["effective_marker"], g["superseded_at"] = None, when
                self.rowcount = 1
        elif sql == pr.SQL_SET_TARGET:
            owner, gid = params
            g = s.generations.get(gid)
            if g and g["owner_id"] == owner and g["effective_marker"] is None:
                for other in self._chain(owner, g["account_id"], g["resource"]):
                    if other["effective_marker"] == 1:
                        raise RuntimeError(1062, "duplicate effective marker")
                g["effective_marker"], g["superseded_at"] = 1, None
                self.rowcount = 1
        elif sql == pr.SQL_INSERT_DECISION:
            s.rollbacks.append(dict(zip(pr.INSERT_COLUMNS, params)))
        elif sql in (pr.SQL_LIST_CHAIN, pr.SQL_LIST_DECISIONS):
            if sql == pr.SQL_LIST_CHAIN:
                chain = sorted(self._chain(*params), key=lambda g: -g["generation_no"])
                self._rows = [
                    (
                        g["id"],
                        g["generation_no"],
                        g["effective_marker"],
                        datetime(2026, 12, g["generation_no"]),
                        datetime(2026, 12, g["generation_no"], 1),
                        g["superseded_at"],
                        s.receipts[g["receipt_id"]]["source_kind"],
                        s.receipts[g["receipt_id"]]["status"],
                        "complete",
                        3,
                        s.receipts[g["receipt_id"]]["approval_ref"] is not None,
                    )
                    for g in chain
                ]
            else:
                self._rows = [
                    (
                        r["id"],
                        r["from_generation_no"],
                        r["to_generation_no"],
                        r["to_source_kind"],
                        r["channel"],
                        r["decided_at"],
                    )
                    for r in s.rollbacks
                ]
        else:  # pragma: no cover - a new statement needs a handler
            raise AssertionError("unexpected SQL")


class FakeConn:
    def __init__(self) -> None:
        self.database = "openbb_portfolio"
        self.committed = State()
        self.work = self.committed
        self.log: list[str] = []
        self.commits = 0

    def cursor(self) -> Cursor:
        return Cursor(self)

    def begin(self) -> None:
        self.work = copy.deepcopy(self.committed)
        self.log.append("BEGIN")

    def commit(self) -> None:
        self.committed = self.work
        self.commits += 1
        self.log.append("COMMIT")

    def rollback(self) -> None:
        self.work = self.committed
        self.log.append("ROLLBACK")

    def close(self) -> None:
        self.log.append("CLOSE")

    # -- seeding ------------------------------------------------------------
    def gen(  # pylint: disable=too-many-arguments
        self,
        no: int,
        *,
        source="csv_import",
        status="committed",
        outcome="accepted",
        effective=False,
        account=ACCOUNT,
        resource="positions",
        owner=OWNER,
        approval=True,
    ) -> str:
        base = 10000 * (
            1
            + (owner != OWNER)
            + 2 * (account != ACCOUNT)
            + 4 * (resource != "positions")
        )
        gid, rid, did = _id(base + no), _id(base + 1000 + no), _id(base + 2000 + no)
        st = self.committed
        st.generations[gid] = {
            "id": gid,
            "owner_id": owner,
            "account_id": account,
            "resource": resource,
            "generation_no": no,
            "receipt_id": rid,
            "effective_marker": 1 if effective else None,
            "superseded_at": None if effective else datetime(2026, 12, no + 1),
        }
        st.receipts[rid] = {
            "owner_id": owner,
            "source_kind": source,
            "status": status,
            "approval_ref": did if approval else None,
        }
        if approval:
            st.decisions[did] = {
                "owner_id": owner,
                "outcome": outcome,
                "candidate_ref": f"snapshot:{no:064d}",
                "decided_by": "owner",
            }
        return gid

    def effective(self) -> list[str]:
        return [
            g["id"]
            for g in self.committed.generations.values()
            if g["effective_marker"] == 1
            and (g["account_id"], g["resource"]) == (ACCOUNT, "positions")
        ]


@pytest.fixture
def world():
    conn = FakeConn()
    g1 = conn.gen(1, source="csv_import")
    g2 = conn.gen(2, source="snaptrade", effective=True)
    return conn, g1, g2


def req(g_to: str, g_cur: str, **kw) -> pr.RollbackRequest:
    base = {
        "owner_id": OWNER,
        "account_id": ACCOUNT,
        "resource": "positions",
        "to_generation_id": g_to,
        "expected_current_generation_id": g_cur,
        "reason": REASON,
    }
    base.update(kw)
    return pr.RollbackRequest(**base)


def run(conn, r, apply=True):
    return pr.rollback_pointer(conn, r, apply=apply, now=lambda: NOW)


def refused(conn, r) -> str:
    before = copy.deepcopy(conn.committed)
    with pytest.raises(pr.RollbackRefused) as info:
        run(conn, r)
    assert conn.committed == before  # nothing written
    return info.value.code


# ---- the move ------------------------------------------------------------------


def test_rollback_moves_the_pointer_and_records_one_decision(world):
    conn, g1, g2 = world
    out = run(conn, req(g1, g2))
    assert out.applied and (out.from_generation_no, out.to_generation_no) == (2, 1)
    assert out.to_source_kind == "csv_import"
    assert conn.effective() == [g1]
    gens = conn.committed.generations
    assert gens[g2]["superseded_at"] == NOW.replace(tzinfo=None)
    assert gens[g1]["superseded_at"] is None
    (row,) = conn.committed.rollbacks
    assert row["decided_by"] == "owner" and row["channel"] == "owner_session"
    assert (row["from_generation_id"], row["to_generation_id"]) == (g2, g1)
    assert row["to_prior_superseded_at"] == datetime(2026, 12, 2)
    assert row["reason"] == REASON and row["decision_sha256"] == out.decision_sha256
    assert row["id"] == out.decision_id and len(out.decision_sha256) == 64
    assert conn.commits == 1


def test_rollback_never_deletes_or_rewrites_facts(world):
    conn, g1, g2 = world
    receipts = copy.deepcopy(conn.committed.receipts)
    decisions = copy.deepcopy(conn.committed.decisions)
    run(conn, req(g1, g2))
    assert conn.committed.receipts == receipts
    assert conn.committed.decisions == decisions
    assert set(conn.committed.generations) == {g1, g2}
    assert not [s for s in conn.log if s.lstrip().upper().startswith("DELETE")]


def test_dry_run_checks_everything_and_writes_nothing(world):
    conn, g1, g2 = world
    out = run(conn, req(g1, g2), apply=False)
    assert not out.applied and out.to_generation_no == 1
    assert conn.effective() == [g2] and conn.committed.rollbacks == []
    assert pr.SQL_UNSET_CURRENT not in conn.log and conn.commits == 0


def test_lock_order_matches_the_publishers():
    assert pr.SQL_LOCK_CHAIN == sp.SQL_LOCK_CHAIN
    for sql in (pr.SQL_LOCK_CHAIN, pr.SQL_LOCK_EFFECTIVE, pr.SQL_LOCK_TARGET):
        assert sql.rstrip().endswith("FOR UPDATE")


def test_acceptance_reads_are_locking_reads_like_the_publisher():
    # #1606: a concurrently committed hold or rejection is waited for, not missed
    for sql in (pr.SQL_TARGET_RECEIPT, pr.SQL_APPROVAL, pr.SQL_REF_DECISIONS):
        assert sql.rstrip().endswith("FOR SHARE")


def test_statement_order(world):
    conn, g1, g2 = world
    run(conn, req(g1, g2))
    order = [
        pr.SQL_LOCK_CHAIN,
        pr.SQL_LOCK_EFFECTIVE,
        pr.SQL_LOCK_TARGET,
        pr.SQL_TARGET_RECEIPT,
        pr.SQL_APPROVAL,
        pr.SQL_NEWER_SOURCES,
        sp.SQL_CONNECTOR_STATES,
        pr.SQL_UNSET_CURRENT,
        pr.SQL_SET_TARGET,
        iv.SQL_LOCK_OPEN,
        iv.SQL_OPEN,
        pr.SQL_INSERT_DECISION,
        "COMMIT",
    ]
    idx = [conn.log.index(s) for s in order]
    assert idx == sorted(idx)


# ---- refusals ------------------------------------------------------------------


def test_stale_expected_pointer_is_refused(world):
    conn, g1, _g2 = world
    g3 = conn.gen(3, source="csv_import")
    assert refused(conn, req(g1, g3)) == "stale_pointer"


def test_target_must_be_earlier_and_not_current(world):
    conn, _g1, g2 = world
    assert refused(conn, req(g2, g2)) == "target_is_current"
    conn2 = FakeConn()
    a = conn2.gen(1, effective=True)
    b = conn2.gen(2)
    assert refused(conn2, req(b, a)) == "target_not_earlier"


@pytest.mark.parametrize(
    ("seed", "code"),
    [
        ({"status": "erased"}, "target_erased"),
        ({"status": "archived"}, "target_not_accepted"),
        ({"status": "rejected"}, "target_not_accepted"),
        ({"outcome": "deferred"}, "target_not_accepted"),
        ({"outcome": "rejected"}, "target_not_accepted"),
        ({"approval": False}, "target_not_accepted"),
    ],
)
def test_target_must_be_accepted_and_not_erased(seed, code):
    conn = FakeConn()
    g1 = conn.gen(1, **seed)
    g2 = conn.gen(2, effective=True)
    assert refused(conn, req(g1, g2)) == code


def test_a_later_owner_rejection_of_the_target_candidate_wins():
    conn = FakeConn()
    g1 = conn.gen(1)
    g2 = conn.gen(2, effective=True)
    conn.committed.decisions[_id(9999)] = {
        "owner_id": OWNER,
        "outcome": "rejected",
        "candidate_ref": f"snapshot:{1:064d}",
        "decided_by": "owner",
    }
    assert refused(conn, req(g1, g2)) == "target_not_accepted"


def test_a_generation_without_an_approval_is_refused_whatever_its_source():
    # legacy CSV imports write no canonical_generations; fail closed regardless
    conn = FakeConn()
    g1 = conn.gen(1, source="csv_legacy", approval=False)
    g2 = conn.gen(2, effective=True, source="snaptrade")
    assert refused(conn, req(g1, g2)) == "target_not_accepted"


def test_foreign_owner_other_account_and_other_resource_are_refused(world):
    conn, _g1, g2 = world
    foreign = conn.gen(1, owner=OTHER_OWNER)
    assert refused(conn, req(foreign, g2)) == "target_not_found"
    assert refused(conn, req(_id(4242), g2)) == "target_not_found"
    other = conn.gen(1, account=OTHER_ACCOUNT)
    assert refused(conn, req(other, g2)) == "target_other_account"
    conn3 = FakeConn()
    cur = conn3.gen(2, effective=True)
    bal = conn3.gen(1, resource="balances")
    assert refused(conn3, req(bal, cur)) == "target_other_resource"


def test_no_effective_generation_is_refused():
    conn = FakeConn()
    assert refused(conn, req(_id(1), _id(2))) == "no_effective_generation"


def _tombstone_in_ledger(binding: str) -> None:
    el.ledger_from_env().append(
        cc.Tombstone(
            id="t-1",
            owner_id=OWNER,
            provider="snaptrade",
            binding_id=binding,
            secret_ref_sha256=el.secret_ref_digest("synthetic-key"),
            preview_sha256="b" * 64,
            erased_at=NOW,
        )
    )


def test_snaptrade_target_passes_the_erasure_fence():
    conn = FakeConn()
    g1 = conn.gen(1, source="snaptrade")
    g2 = conn.gen(2, source="snaptrade", effective=True)
    assert run(conn, req(g1, g2), apply=False).to_source_kind == "snaptrade"
    _tombstone_in_ledger("old-binding")  # restored DB lacks the tombstone row
    assert refused(conn, req(g1, g2)) == "restore_fence_closed"
    conn.committed.tombstones = [("t-1", "old-binding")]
    conn.committed.binding_ids = ["old-binding"]  # the erased binding is back
    assert refused(conn, req(g1, g2)) == "connector_erased"


def test_snaptrade_target_refuses_a_ledger_behind_the_db_anchor():
    # #1637: the DB anchor says the ledger had more entries than the file holds
    conn = FakeConn()
    g1 = conn.gen(1, source="snaptrade")
    g2 = conn.gen(2, source="csv_import", effective=True)
    conn.committed.ledger_anchor = (5, "c" * 64)
    assert refused(conn, req(g1, g2)) == "ledger_truncated"


def test_csv_target_is_not_fenced_by_the_connector_ledger(monkeypatch, world):
    conn, g1, g2 = world
    monkeypatch.delenv(el.LEDGER_ENV)
    assert run(conn, req(g1, g2)).to_source_kind == "csv_import"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"resource": "activities"}, "unsupported_resource"),
        ({"resource": "orders"}, "unsupported_resource"),
        ({"account_id": "acct-1"}, "invalid_id"),
        ({"reason": "   "}, "reason_required"),
        ({"reason": "x" * 501}, "reason_too_long"),
        ({"reason": "line\nbreak"}, "reason_invalid"),
        ({"channel": "agent"}, "invalid_channel"),
    ],
)
def test_malformed_requests_are_refused_before_any_sql(world, change, code):
    conn, g1, g2 = world
    with pytest.raises(pr.RollbackRefused) as info:
        run(conn, replace(req(g1, g2), **change))
    assert info.value.code == code and conn.log == []


def test_refuses_another_database(world):
    conn, g1, g2 = world
    conn.database = "openbb_fmp_cache_test"
    with pytest.raises(pr.RollbackRefused) as info:
        run(conn, req(g1, g2))
    assert info.value.code == "refused_database"


def test_connect_refuses_live_schemas_and_uses_own_settings():
    with pytest.raises(pr.RollbackRefused):
        pr.connect_rollback("openbb_fmp_cache_test")
    seen = {}

    class _C:
        def autocommit(self, flag):
            seen["autocommit"] = flag

    def connect(database, env_prefix):
        seen.update(database=database, prefix=env_prefix)
        return _C()

    pr.connect_rollback(connect=connect)
    assert seen == {
        "database": "openbb_portfolio",
        "prefix": "PDP_POINTER_ROLLBACK_DB_",
        "autocommit": False,
    }


# ---- hashing, logging, listing, CLI ----------------------------------------------


def test_decision_hash_binds_reason_and_generations(world):
    conn, g1, g2 = world
    a = run(conn, req(g1, g2), apply=False).decision_sha256
    assert run(conn, req(g1, g2), apply=False).decision_sha256 == a
    b = run(conn, req(g1, g2, reason="another reason"), apply=False)
    assert b.decision_sha256 != a


def test_logs_carry_codes_and_numbers_not_the_reason(world, caplog):
    conn, g1, g2 = world
    with caplog.at_level(logging.INFO):
        run(conn, req(g1, g2))
        with pytest.raises(pr.RollbackRefused):
            run(conn, req(g1, g2))
    assert "SnapTrade batch disputed" not in caplog.text
    assert "refused: stale_pointer" in caplog.text


def test_list_chain_labels_the_rollback(world):
    conn, g1, g2 = world
    before = pr.list_chain(conn, OWNER, ACCOUNT, "positions")
    assert before["effective_generation_id"] == g2 and not before["rolled_back"]
    run(conn, req(g1, g2))
    after = pr.list_chain(conn, OWNER, ACCOUNT, "positions")
    assert after["effective_generation_id"] == g1 and after["rolled_back"]
    assert [d["to_generation_no"] for d in after["decisions"]] == [1]
    assert {"generation_no", "source_kind", "receipt_status"} <= set(
        after["generations"][0]
    )
    with pytest.raises(pr.RollbackRefused):
        pr.list_chain(conn, OWNER, ACCOUNT, "activities")


ENV = {"IMPORT_WIZARD_OWNER_ID": OWNER}


def _cli_args(g1: str, g2: str, reason_file: Any) -> list[str]:
    return [
        "rollback",
        "--owner",
        OWNER,
        "--account",
        ACCOUNT,
        "--resource",
        "positions",
        "--to",
        g1,
        "--expect-current",
        g2,
        "--reason-file",
        str(reason_file),
    ]


@pytest.fixture
def reason_file(tmp_path):
    path = tmp_path / "reason.txt"
    path.write_text(REASON + "\r\n", encoding="utf-8")
    return path


def test_cli_is_dry_run_unless_apply(world, reason_file):
    conn, g1, g2 = world
    args = _cli_args(g1, g2, reason_file)
    lines: list[str] = []
    assert pr.main(args, connect=lambda: conn, out=lines.append, environ=ENV) == 0
    assert json.loads(lines[-1])["applied"] is False and conn.effective() == [g2]
    assert (
        pr.main([*args, "--apply"], connect=lambda: conn, out=lines.append, environ=ENV)
        == 0
    )
    assert conn.effective() == [g1]
    assert conn.committed.rollbacks[0]["channel"] == "operator_cli"
    assert (
        pr.main([*args, "--apply"], connect=lambda: conn, out=lines.append, environ=ENV)
        == 2
    )
    assert json.loads(lines[-1]) == {"refused": "stale_pointer"}
    assert REASON not in "".join(lines)


# ---- #1696: reason from a file (hash only) and the owner binding ----------------


def test_cli_stores_only_the_reason_hash(world, reason_file, caplog):
    conn, g1, g2 = world
    lines: list[str] = []
    with caplog.at_level(logging.DEBUG):
        code = pr.main(
            [*_cli_args(g1, g2, reason_file), "--apply"],
            connect=lambda: conn,
            out=lines.append,
            environ=ENV,
        )
    assert code == 0, lines
    digest = hashlib.sha256(REASON.encode("utf-8")).hexdigest()
    row = conn.committed.rollbacks[0]
    assert row["reason"] == f"sha256:{digest}"
    assert "disputed" not in json.dumps(row, default=str)
    assert "disputed" not in "".join(lines) and "disputed" not in caplog.text


LEGACY_REASON = "canary-1714 legacy inline reason text"


def _legacy_argvs(g1: str, g2: str, reason_file: Any) -> list[list[str]]:
    full = _cli_args(g1, g2, reason_file)
    listing = full[:7]
    return [
        # #1714: with --reason-file present argparse used to echo the text
        [*full, "--reason", LEGACY_REASON],
        [*full, "--apply", f"--reason={LEGACY_REASON}"],
        [*full[:-2], "--reason", LEGACY_REASON],  # without --reason-file
        [*full[:-2], "--reason", LEGACY_REASON, *full[-2:]],  # before --reason-file
        [*full, "--reason", *LEGACY_REASON.split()],  # unquoted: several tokens
        ["--reason", LEGACY_REASON, *full],  # before the subcommand
        [*listing, "--reason", LEGACY_REASON],
    ]


@pytest.mark.parametrize("which", range(7))
def test_cli_refuses_legacy_inline_reason_without_echo(
    world, reason_file, capsys, caplog, which
):
    conn, g1, g2 = world
    argv = _legacy_argvs(g1, g2, reason_file)[which]
    connects: list[int] = []
    with caplog.at_level(logging.DEBUG):
        code = pr.main(
            argv,
            connect=lambda: connects.append(1) or conn,
            out=print,
            environ=ENV,
        )
    captured = capsys.readouterr()
    assert code == 2
    assert json.loads(captured.out) == {"refused": "reason_flag_removed"}
    assert connects == [] and conn.committed.rollbacks == []
    for word in ("canary-1714", "legacy", "inline"):
        assert word not in captured.out
        assert word not in captured.err
        assert word not in caplog.text


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (None, "reason_unreadable"),
        ("  \n", "reason_invalid"),
        ("x" * 501, "reason_invalid"),
    ],
)
def test_cli_refuses_a_bad_reason_file(world, tmp_path, content, code):
    conn, g1, g2 = world
    path = tmp_path / "r.txt"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    lines: list[str] = []
    connects: list[int] = []

    def connect():
        connects.append(1)
        return conn

    rc = pr.main(
        [*_cli_args(g1, g2, path), "--apply"],
        connect=connect,
        out=lines.append,
        environ=ENV,
    )
    assert rc == 2 and json.loads(lines[-1]) == {"refused": code}
    assert connects == [] and conn.committed.rollbacks == []


@pytest.mark.parametrize(
    ("environ", "code"),
    [
        ({}, "owner_unconfigured"),
        ({"IMPORT_WIZARD_OWNER_ID": OTHER_OWNER}, "owner_mismatch"),
    ],
)
@pytest.mark.parametrize("command", ["list", "rollback"])
def test_cli_requires_the_owner_binding(world, reason_file, environ, code, command):
    conn, g1, g2 = world
    args = _cli_args(g1, g2, reason_file)
    if command == "list":
        args = ["list", *args[1:7]]
    lines: list[str] = []
    connects: list[int] = []

    def connect():
        connects.append(1)
        return conn

    rc = pr.main(args, connect=connect, out=lines.append, environ=environ)
    assert rc == 2 and json.loads(lines[-1]) == {"refused": code}
    assert connects == []


def test_cli_list_with_the_owner_binding(world):
    conn, _g1, g2 = world
    lines: list[str] = []
    args = ["list", "--owner", OWNER, "--account", ACCOUNT, "--resource", "positions"]
    assert pr.main(args, connect=lambda: conn, out=lines.append, environ=ENV) == 0
    assert json.loads(lines[-1])["effective_generation_id"] == g2


# ---- in-force history (#1643; replaces the #1640 history_conflict guard) --------


def _open(conn, gid, at, account=ACCOUNT, resource="positions"):
    """Seed the chain's open interval (what the publisher wrote for ``gid``)."""
    conn.committed.intervals.append(
        {
            "id": len(conn.committed.intervals) + 1,
            "owner_id": OWNER,
            "account_id": account,
            "resource": resource,
            "generation_id": gid,
            "generation_no": None,
            "in_force_from": at,
            "in_force_to": None,
            "opened_by": "publish",
        }
    )


def test_rollback_closes_the_open_interval_and_opens_the_target():
    conn = FakeConn()
    g1 = conn.gen(1)
    g2 = conn.gen(2, source="snaptrade", effective=True)
    t2 = datetime(2026, 12, 3)
    _open(conn, g2, t2)
    run(conn, req(g1, g2))
    stamp = NOW.replace(tzinfo=None)
    assert interval_fakes.history(conn.committed, ACCOUNT, "positions") == [
        (g2, t2, stamp, "publish"),
        (g1, stamp, None, "rollback"),
    ]


def test_dry_run_writes_no_interval(world):
    conn, g1, g2 = world
    run(conn, req(g1, g2), apply=False)
    assert conn.committed.intervals == []


def test_second_rollback_below_an_earlier_one_is_allowed_and_history_exact():
    # g1 csv, g2 csv, g3 snaptrade -> roll back to g1 -> g4 -> roll back to g2:
    # the #1640 guard refused the last move (history_conflict); the intervals
    # keep every earlier period exact, so it is allowed now.
    conn = FakeConn()
    g1 = conn.gen(1)
    g2 = conn.gen(2)
    g3 = conn.gen(3, source="snaptrade", effective=True)
    _open(conn, g3, datetime(2026, 12, 4))
    t_rb1 = datetime(2026, 12, 10, 12)
    pr.rollback_pointer(conn, req(g1, g3), apply=True, now=lambda: t_rb1)
    gens = conn.committed.generations
    later = datetime(2026, 12, 20)
    g4 = conn.gen(4, source="snaptrade")
    gens[g1].update(effective_marker=None, superseded_at=later)
    gens[g4].update(effective_marker=1, superseded_at=None)
    ints = conn.committed.intervals
    ints[-1]["in_force_to"] = later
    _open(conn, g4, later)
    t_rb2 = datetime(2026, 12, 22)
    result = pr.rollback_pointer(conn, req(g2, g4), apply=True, now=lambda: t_rb2)
    assert result.to_generation_no == 2
    st = conn.committed
    at = interval_fakes.in_force
    assert at(st, ACCOUNT, "positions", datetime(2026, 12, 5)) == g3
    assert at(st, ACCOUNT, "positions", datetime(2026, 12, 15)) == g1
    assert at(st, ACCOUNT, "positions", datetime(2026, 12, 21)) == g4
    assert at(st, ACCOUNT, "positions", datetime(2026, 12, 23)) == g2


def test_a_target_without_a_superseded_at_is_no_longer_refused():
    conn = FakeConn()
    g1 = conn.gen(1)
    g2 = conn.gen(2, effective=True)
    conn.committed.generations[g1]["superseded_at"] = None
    assert run(conn, req(g1, g2)).to_generation_no == 1


# ---- connector fence (PRD 21 steps 1-2) -------------------------------------------


@pytest.mark.parametrize(
    ("states", "links", "ok"),
    [
        (["ready"], ["snaptrade"], False),
        (["ready"], ["csv_import", "snaptrade"], False),
        (["paused"], ["snaptrade"], True),
        (["disconnected"], ["snaptrade"], True),
        (["ready", "paused"], ["snaptrade"], True),
        (["ready"], [], True),  # the owner excluded the account's link
        (["ready"], ["csv_import"], True),
    ],
)
def test_rolling_away_from_snaptrade_needs_the_connector_stopped(
    world, states, links, ok
):
    conn, g1, g2 = world  # g2 (effective) is SnapTrade
    conn.committed.connector_states = states
    conn.committed.link_kinds = links
    if ok:
        assert run(conn, req(g1, g2)).applied
    else:
        assert refused(conn, req(g1, g2)) == "connector_fence_open"


def test_a_newer_snaptrade_generation_above_the_current_one_is_fenced_too():
    conn = FakeConn()
    g1 = conn.gen(1)
    g2 = conn.gen(2, effective=True)  # csv, effective after an earlier rollback
    g3 = conn.gen(3, source="snaptrade")
    conn.committed.generations[g3]["superseded_at"] = datetime(2026, 12, 9)
    conn.committed.connector_states = ["ready"]
    assert refused(conn, req(g1, g2)) == "connector_fence_open"
    conn.committed.link_kinds = []
    assert run(conn, req(g1, g2)).applied


def test_csv_only_chains_skip_the_connector_reads():
    conn = FakeConn()
    g1 = conn.gen(1)
    g2 = conn.gen(2, effective=True)
    conn.committed.connector_states = ["ready"]
    run(conn, req(g1, g2))
    assert sp.SQL_CONNECTOR_STATES not in conn.log


def test_list_suggests_the_newest_earlier_committed_non_snaptrade_generation():
    conn = FakeConn()
    conn.gen(1)
    g2 = conn.gen(2, source="manual")
    conn.gen(3, source="snaptrade")
    conn.gen(4, source="csv_import", status="archived")
    conn.gen(5, source="snaptrade", effective=True)
    out = pr.list_chain(conn, OWNER, ACCOUNT, "positions")
    assert [g["generation_id"] for g in out["generations"] if g["suggested"]] == [g2]
    assert len(out["generations"]) == 5  # every generation is listed


def test_list_never_suggests_a_legacy_generation_without_approval():
    """#1625: csv_legacy generations have no approval; the POST refuses them."""
    conn = FakeConn()
    g1 = conn.gen(1, source="manual")
    g2 = conn.gen(2, source="csv_legacy", approval=False)
    conn.gen(3, source="manual", effective=True)
    out = pr.list_chain(conn, OWNER, ACCOUNT, "positions")
    assert [g["generation_id"] for g in out["generations"] if g["suggested"]] == [g1]
    with pytest.raises(pr.RollbackRefused) as info:
        run(conn, req(g2, conn.effective()[0]))
    assert info.value.code == "target_not_accepted"
