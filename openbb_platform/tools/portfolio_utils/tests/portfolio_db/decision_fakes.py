"""In-memory stand-in for the tables the FS-027 decision persister touches (#1606).

Dispatches on the persister's named SQL constants (never on free SQL text), keeps
committed and in-transaction state apart and restores on rollback. The live test
(``test_decision_persister_live.py``) checks the same flows on MySQL 8.4.
"""

# ruff: noqa: D101, D102, D103, D107

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from portfolio_utils.portfolio_db.publish import decisions as dp

# the account the persister tests' candidates use; an auto policy binds it (#1578)
DEFAULT_ACCOUNT = str(uuid.UUID(int=2))


class DuplicateKey(Exception):
    """Mimics ``pymysql.IntegrityError`` (errno 1062)."""

    def __init__(self) -> None:
        super().__init__(1062, "duplicate entry")


@dataclass
class State:
    epochs: dict[str, list[int]] = field(default_factory=dict)
    # id -> (owner, mode, resource, account_id, effective_from, effective_to)
    policies: dict[str, tuple] = field(default_factory=dict)
    # id -> column dict
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)


class Cursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self._rows: list[tuple] = []

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def execute(self, sql: str, params: Any = None) -> None:
        conn = self.conn
        conn.log.append(sql)
        s = conn.work
        self._rows = []
        if sql == dp.SQL_DATABASE:
            self._rows = [(conn.database,)]
        elif sql == dp.SQL_SQL_MODE:
            self._rows = [(conn.sql_mode,)]
        elif sql == dp.SQL_ISOLATION:
            pass
        elif sql == dp.SQL_EPOCHS:
            self._rows = [(e,) for e in s.epochs.get(params[0], [])]
        elif sql == dp.SQL_POLICY:
            owner, pid = params
            p = s.policies.get(pid)
            if p is not None and p[0] == owner:
                self._rows = [p[1:]]
        elif sql == dp.SQL_EXISTING:
            owner, ref = params
            self._rows = sorted(
                (
                    did,
                    d["outcome"],
                    d["decided_by"],
                    d["policy_epoch"],
                    d["discrepancy_class"],
                    d.get("owner_review_sha256"),
                )
                for did, d in s.decisions.items()
                if d["owner_id"] == owner and d["candidate_ref"] == ref
            )
        elif sql == dp.SQL_INSERT:
            row = dict(zip(dp.INSERT_COLUMNS, params))
            if conn.fail_insert is not None:
                exc, conn.fail_insert = conn.fail_insert, None
                raise exc
            if row["id"] in s.decisions:
                raise DuplicateKey()
            if row["decided_by"] == "auto_policy" and row["outcome"] != "deferred":
                cancel = (row["outcome"], row["discrepancy_class"]) == (
                    "rejected",
                    "cancelled_at_source",
                )
                mode = dp.CANCEL_MODE if cancel else dp.AUTO_MODE
                p = s.policies.get(row["approval_policy_id"] or "")
                if p is None or p[0] != row["owner_id"] or p[1] != mode:
                    raise RuntimeError("trigger: auto_policy needs a policy")
            s.decisions[row["id"]] = row
        else:  # pragma: no cover - unknown SQL is a test bug
            raise AssertionError(f"unexpected SQL: {sql}")


class FakeConn:
    def __init__(self, state: State, database: str = dp.PORTFOLIO_DATABASE) -> None:
        self.committed = state
        self.work = state
        self.database = database
        self.sql_mode = "STRICT_TRANS_TABLES"
        self.log: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_insert: BaseException | None = None
        self.in_txn = False

    def cursor(self) -> Cursor:
        return Cursor(self)

    def begin(self) -> None:
        self.work = copy.deepcopy(self.committed)
        self.in_txn = True

    def commit(self) -> None:
        self.committed = self.work
        self.commits += 1
        self.in_txn = False

    def rollback(self) -> None:
        self.work = self.committed
        self.rollbacks += 1
        self.in_txn = False


def policy(
    state: State,
    owner: str,
    pid: str,
    *,
    mode: str = "auto_within_tolerance",
    resource: str = "activities",
    account: str | None = DEFAULT_ACCOUNT,
    start: datetime = datetime(2026, 1, 1),
    end: datetime | None = None,
) -> str:
    state.policies[pid] = (owner, mode, resource, account, start, end)
    return pid


def owner_row(  # pylint: disable=too-many-arguments
    state: State,
    owner: str,
    did: str,
    ref: str,
    outcome: str,
    *,
    epoch: int = 1,
    decided_by: str = "owner",
    klass: str = "owner_review",
    review: str | None = None,
) -> None:
    state.decisions[did] = {
        "id": did,
        "owner_id": owner,
        "candidate_ref": ref,
        "outcome": outcome,
        "decided_by": decided_by,
        "policy_epoch": epoch,
        "discrepancy_class": klass,
        "owner_review_sha256": review,
    }
