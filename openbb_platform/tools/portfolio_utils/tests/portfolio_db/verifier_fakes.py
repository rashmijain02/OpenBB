"""In-memory read side for the SC-017 rebuild verifier (#1649).

Wraps the state a publisher fake (``snapshot_fakes`` / ``activity_fakes``) left
after a real publish, plus mirror rows, aliases, account links and tombstones,
and answers only the verifier's named SQL constants. Any other statement fails
the test, and every statement is recorded so tests can assert it never writes.
"""

# ruff: noqa: D101, D102, D103, D107

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from portfolio_utils.portfolio_db import rebuild_verifier as rv

MIRROR = "openbb_snaptrade_cache"


@dataclass
class Mirror:
    batches: dict[str, dict[str, Any]] = field(default_factory=dict)
    positions: dict[str, list[tuple]] = field(default_factory=dict)
    balances: dict[str, list[tuple]] = field(default_factory=dict)


class VerifyCursor:
    def __init__(self, conn: VerifyConn) -> None:
        self.conn = conn
        self._rows: list[tuple] = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def execute(self, sql: str, params: Any = None) -> None:  # noqa: PLR0912
        c = self.conn
        c.log.append(sql)
        s = c.state
        m = rv.mirror_sql(MIRROR)
        self._rows = []
        if sql == rv.SQL_DATABASE:
            self._rows = [(c.database,)]
        elif sql == rv.SQL_BEGIN:
            c.began += 1
        elif sql in (rv.SQL_GENERATION_BY_ID, rv.SQL_GENERATION_BY_NO):
            owner, account, resource, key = params
            col = "id" if sql == rv.SQL_GENERATION_BY_ID else "generation_no"
            self._rows = [
                (
                    g["id"],
                    g["generation_no"],
                    g["snapshot_id"],
                    g["receipt_id"],
                    g["valid_as_of"],
                    g["effective_marker"],
                )
                for g in s.generations.values()
                if (g["owner_id"], g["account_id"], g["resource"], g[col])
                == (owner, account, resource, key)
            ]
        elif sql == rv.SQL_ERASED_RECEIPTS:
            owner, target, source = params
            self._rows = [
                (r["id"],)
                for r in s.receipts.values()
                if (r["owner_id"], r["target"], r["source_kind"], r["status"])
                == (owner, target, source, "erased")
            ][:1]
        elif sql == rv.SQL_TOMBSTONES:  # binding ids of the owner's tombstones
            self._rows = [(t,) for t in c.tombstones]
        elif sql == rv.SQL_SOURCE_BINDINGS:
            owner, account, source = params
            self._rows = [
                (link[3],) for link in c.links if link[:3] == (owner, account, source)
            ]
        elif sql == rv.SQL_RECEIPT:
            owner, rid = params
            r = s.receipts.get(rid)
            if r and r["owner_id"] == owner:
                self._rows = [
                    (
                        r["id"],
                        r["candidate_sha256"],
                        r["source_kind"],
                        r["target"],
                        r["approval_ref"],
                        r["record_counts"],
                        r["status"],
                    )
                ]
        elif sql == rv.SQL_SNAPSHOT:
            owner, sid = params
            v = s.snapshots.get(sid)
            if v and v["owner_id"] == owner:
                self._rows = [
                    tuple(
                        v[k]
                        for k in (
                            "id",
                            "account_id",
                            "resource",
                            "source_kind",
                            "valid_as_of",
                            "observed_at",
                            "completeness",
                            "row_count",
                            "candidate_sha256",
                            "source_ref",
                            "adapter_version",
                            "normalizer_version",
                        )
                    )
                ]
        elif sql == rv.SQL_POSITIONS:
            owner, sid = params
            self._rows = [
                tuple(p[k] for k in rv._POSITION_READ)
                for p in s.positions
                if (p["owner_id"], p["snapshot_id"]) == (owner, sid)
            ]
        elif sql == rv.SQL_BALANCES:
            owner, sid = params
            self._rows = [
                tuple(b[k] for k in rv._BALANCE_READ)
                for b in s.balances
                if (b["owner_id"], b["snapshot_id"]) == (owner, sid)
            ]
        elif sql == rv.SQL_LINEAGE:
            owner, table, ref = params
            self._rows = [
                (
                    lg["source_kind"],
                    lg["source_ref"],
                    lg["normalizer_version"],
                    lg["receipt_id"],
                )
                for lg in s.lineage
                if (lg["owner_id"], lg["canonical_table"], lg["canonical_ref"])
                == (owner, table, ref)
            ]
        elif sql == rv.SQL_DECISION:
            owner, did = params
            d = s.decisions.get((owner, did))
            if d:
                self._rows = [c.decision_row(did, d)]
        elif sql == rv.SQL_ACCOUNT_LINK:
            if tuple(params) in c.links:
                self._rows = [("link-1",)]
        elif sql == rv.SQL_ALIASES:
            self._rows = sorted(c.aliases.items())
        elif sql == rv.SQL_SUPERSESSIONS:  # #1607
            owner, gid = params
            self._rows = [
                (x["retiring_revision_id"], x["new_activity_id"])
                for x in s.supersessions
                if (x["owner_id"], x["generation_id"]) == (owner, gid)
            ]
        elif sql == rv.SQL_REVISIONS:
            owner, gid = params
            out = []
            for r in s.revisions.values():
                if (r["owner_id"], r["generation_id"]) != (owner, gid):
                    continue
                a = s.activities[r["activity_id"]]
                out.append(
                    (
                        r["id"],
                        r["valid_as_of"],
                        r["original_type"],
                        *(
                            r[c2]
                            for n in rv._act.REVISION_AMOUNTS
                            for c2 in (n, f"{n}_state")
                        ),
                        r["currency"],
                        r["description"],
                        r["content_sha256"],
                        a["activity_class"],
                        a["trade_date"],
                        a["trade_at"],
                        a["time_precision"],
                        a["settle_date"],
                        a["instrument_id"],
                        a["account_id"],
                    )
                )
            self._rows = out
        elif sql == m["batch"]:
            b = c.mirror.batches.get(params[0])
            if b:
                self._rows = [
                    tuple(
                        b[k]
                        for k in (
                            "id",
                            "binding_id",
                            "remote_account_id",
                            "resource",
                            "completion_state",
                            "row_count",
                            "adapter_version",
                            "committed_at",
                        )
                    )
                ]
        elif sql == m["positions"]:
            self._rows = list(c.mirror.positions.get(params[0], []))
        elif sql == m["balances"]:
            self._rows = list(c.mirror.balances.get(params[0], []))
        else:  # pragma: no cover - a new statement needs a handler
            raise AssertionError("unexpected SQL")


class VerifyConn:
    """Read-only view over a publisher fake's committed state."""

    def __init__(self, pub_conn: Any, database: str = "openbb_portfolio") -> None:
        self.pub = pub_conn
        self.state = pub_conn.committed
        self.database = database
        self.log: list[str] = []
        self.began = 0
        self.rollbacks = 0
        self.commits = 0
        self.closed = False
        self.tombstones: list[str] = []  # binding ids
        # (owner, account, source_kind, binding_id, remote_account_id)
        self.links: set[tuple] = set()
        self.aliases: dict[str, str] = {}
        self.mirror = Mirror()

    def decision_row(self, did: str, d: tuple) -> tuple:
        if len(d) == 3:  # snapshot fake: (outcome, ref, epoch) + side tables
            outcome, ref, _epoch = d
            by = self.pub.decided_by.get(did, "owner")
            default = ref.split(":", 1)[-1] if by == "owner" else None
            return (ref, outcome, by, self.pub.review.get(did, default))
        outcome, ref = d[0], d[1]  # activity fake rows
        return (ref, outcome, "owner", None)

    def cursor(self) -> VerifyCursor:
        return VerifyCursor(self)

    def rollback(self) -> None:
        self.rollbacks += 1

    def commit(self) -> None:  # pragma: no cover - the verifier never commits
        self.commits += 1

    def close(self) -> None:
        self.closed = True
