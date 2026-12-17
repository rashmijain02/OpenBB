"""In-memory DB-API fake for the owner decision writer (#1571).

Dispatches on the writer's named SQL constants, buffers inserts until commit
and mimics the ``migrate_owner_decisions`` trigger (an owner row needs the
review binding, an automatic row must not carry it). Synthetic data only.
"""

# ruff: noqa: D101, D102, D107

from __future__ import annotations

from typing import Any

from portfolio_utils.portfolio_db.publish import owner_decisions as od


class FakeDbError(Exception):
    """Carries a MySQL-like error code in ``args[0]``."""


class FakeCursor:
    def __init__(self, conn: FakeOwnerConn) -> None:
        self.conn = conn
        self._rows: list[tuple] = []

    def execute(self, sql: str, args: tuple = ()) -> None:
        self.conn.log.append(sql)
        c = self.conn
        if c.fail_on and c.fail_on in sql:
            raise FakeDbError(2013, "lost connection")
        if sql == od.SQL_DATABASE:
            self._rows = [(c.database,)]
        elif sql == od.SQL_ISOLATION:
            self._rows = []
        elif sql == od.SQL_EPOCHS:
            self._rows = [(e,) for e in c.epochs.get(args[0], [])]
        elif sql in (od.SQL_REF_ROWS, od.SQL_REF_ROWS_LOCKED):
            owner, ref = args
            self._rows = [
                (r["id"], r["outcome"], r["decided_by"], r["policy_epoch"], r["review"])
                for r in sorted(c.visible(), key=lambda r: r["id"])
                if r["owner_id"] == owner and r["candidate_ref"] == ref
            ]
        elif sql == od.SQL_INSERT:
            row = dict(zip(od.INSERT_COLUMNS, args))
            if c.race_once and row["id"] in c.race_once:
                c.race_once.discard(row["id"])
                c.rows.append(self._stored(row))
                raise FakeDbError(1062, "duplicate")
            if c.deadlock_once:
                c.deadlock_once = False
                raise FakeDbError(1213, "deadlock")
            if any(r["id"] == row["id"] for r in c.visible()):
                raise FakeDbError(1062, "duplicate")
            if (row["decided_by"] == "owner") != (row[od.REVIEW_COLUMN] is not None):
                raise FakeDbError(1644, "trigger")
            c.pending.append(self._stored(row))
        else:  # pragma: no cover - unexpected SQL is a test bug
            raise AssertionError(f"unexpected SQL: {sql}")

    @staticmethod
    def _stored(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "owner_id": row["owner_id"],
            "candidate_ref": row["candidate_ref"],
            "outcome": row["outcome"],
            "decided_by": row["decided_by"],
            "policy_epoch": row["policy_epoch"],
            "review": row[od.REVIEW_COLUMN],
            "discrepancy_class": row["discrepancy_class"],
            "source": row["compared_source_kind"],
        }

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def close(self) -> None:
        return None


class FakeOwnerConn:
    """One shared store; each instance is a connection with its own txn buffer."""

    def __init__(self, database: str = od.PORTFOLIO_DATABASE) -> None:
        self.database = database
        self.epochs: dict[str, list[int]] = {}
        self.rows: list[dict[str, Any]] = []
        self.pending: list[dict[str, Any]] = []
        self.log: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.fail_on: str | None = None
        self.race_once: set[str] = set()
        self.deadlock_once = False

    def visible(self) -> list[dict[str, Any]]:
        return self.rows + self.pending

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def begin(self) -> None:
        self.pending = []

    def commit(self) -> None:
        self.rows.extend(self.pending)
        self.pending = []
        self.commits += 1

    def rollback(self) -> None:
        self.pending = []
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True

    def seed(self, owner: str, ref: str, outcome: str, by: str, epoch: int = 1):
        review = "a" * 64 if by == "owner" else None
        self.rows.append(
            {
                "id": f"seed-{len(self.rows):04d}",
                "owner_id": owner,
                "candidate_ref": ref,
                "outcome": outcome,
                "decided_by": by,
                "policy_epoch": epoch,
                "review": review,
                "discrepancy_class": "none",
                "source": "snaptrade",
            }
        )
