"""In-memory ``canonical_generation_intervals`` for the publisher fakes (#1643).

``handle(state, cursor, sql, params)`` returns True when it executed one of
the :mod:`portfolio_utils.portfolio_db.intervals` statements against
``state.intervals`` (a list of dicts), enforcing the table's invariants: at
most one open interval per chain, ``in_force_to >= in_force_from`` and the
``BEFORE INSERT`` trigger's rule for a writer (an open interval that starts no
earlier than the chain's latest bound).
"""

from __future__ import annotations

from typing import Any

from portfolio_utils.portfolio_db import intervals as iv


class IntervalViolation(AssertionError):
    """A write the MySQL table would refuse (unique open marker or CHECK)."""


def _chain(r: dict[str, Any]) -> tuple:
    return (r["owner_id"], r["account_id"], r["resource"])


def handle(state: Any, cur: Any, sql: str, params: Any) -> bool:
    """Execute one interval statement on ``state``; False when ``sql`` is another."""
    rows: list[dict[str, Any]] = state.intervals
    if sql == iv.SQL_LOCK_OPEN:
        chain = tuple(params)
        cur._rows = [
            (r["id"], r["generation_id"], r["in_force_from"])
            for r in rows
            if _chain(r) == chain and r["in_force_to"] is None
        ]
        return True
    if sql == iv.SQL_LAST_END:
        chain = tuple(params)
        ends = [
            r["in_force_to"]
            for r in rows
            if _chain(r) == chain and r["in_force_to"] is not None
        ]
        cur._rows = [(max(ends) if ends else None,)]
        return True
    if sql == iv.SQL_CLOSE:
        at, owner, iid = params
        cur.rowcount = 0
        for r in rows:
            if r["id"] == iid and r["owner_id"] == owner and r["in_force_to"] is None:
                if at < r["in_force_from"]:
                    raise IntervalViolation("in_force_to before in_force_from")
                r["in_force_to"] = at
                cur.rowcount = 1
        return True
    if sql == iv.SQL_OPEN:
        rec = dict(zip(iv.INSERT_COLUMNS, params))
        if any(_chain(r) == _chain(rec) and r["in_force_to"] is None for r in rows):
            raise IntervalViolation("a second open interval")
        bounds = [
            r["in_force_to"] or r["in_force_from"]
            for r in rows
            if _chain(r) == _chain(rec)
        ]
        if bounds and rec["in_force_from"] < max(bounds):
            raise IntervalViolation("an interval opened before the chain's last bound")
        rec.update(id=len(rows) + 1, in_force_to=None)
        rows.append(rec)
        return True
    return False


def history(state: Any, account: str, resource: str) -> list[tuple]:
    """``(generation_id, in_force_from, in_force_to, opened_by)`` in id order."""
    return [
        (r["generation_id"], r["in_force_from"], r["in_force_to"], r["opened_by"])
        for r in state.intervals
        if (r["account_id"], r["resource"]) == (account, resource)
    ]


def in_force(state: Any, account: str, resource: str, at: Any) -> Any:
    """Return the generation id the as-of rule picks at ``at`` (None: none/erased)."""
    hits = [
        r
        for r in state.intervals
        if (r["account_id"], r["resource"]) == (account, resource)
        and r["in_force_from"] <= at
        and (r["in_force_to"] is None or r["in_force_to"] > at)
    ]
    hits.sort(key=lambda r: (r["in_force_from"], r["id"]))
    return hits[-1]["generation_id"] if hits else None
