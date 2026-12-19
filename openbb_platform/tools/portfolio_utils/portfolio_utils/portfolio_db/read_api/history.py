"""Canonical positions-history series of the read API (#1770, after #1729).

The same series as the in-process widget reader
(``openbb_portfolio.canonical.history``), served over the read API:

* every accepted positions generation of the owner (the effective one and the
  superseded ones) of a non-excluded account is a candidate;
* **rolled-away generations are left out (#1659)**: per chain, a generation
  whose latest in-force interval is followed by one of a lower generation
  number was rolled back from by the owner; one put back in force later is
  shown again. Only the count of the generations the series would otherwise
  have listed is reported (``rolled_back_excluded``), never their ids;
* **erased generations never appear (#1658, FS-039)**: the eraser deletes them
  with their snapshots and keeps only their interval bounds, with no
  generation id and their number. Such an erased interval is never a
  candidate, but it still counts as a later, lower-numbered move, so the
  predecessor the erasure restored is shown and an owner rollback stays in
  force;
* a point is a market day (America/New_York) on which a generation was dated;
  its totals use, per account, the latest generation dated on or before that
  day. A point that misses an account, or uses a ``partial`` /
  ``legacy_unverified`` generation, is ``partial``; with more than one
  currency no total is summed (``mixed_currency``). An unknown value is
  unknown (null), never 0.

Wire encoding follows the read API (``codec``): totals are exact decimal
strings and generation ids/numbers are lists, where the widget rows use floats
and comma-joined text.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from ...import_wizard.account_value import market_day
from . import codec

UNVERIFIED = frozenset({"partial", "legacy_unverified"})


@dataclass
class _Gen:
    gid: str
    account: str
    no: int
    day: str
    completeness: str
    rows: list[tuple] = field(default_factory=list)


def rolled_away(rows: Iterable[tuple]) -> set[str]:
    """Return the generation ids the owner rolled back from, not put back (#1659).

    ``rows`` are ``(account_id, id, generation_id, generation_no,
    in_force_from)`` interval rows of the positions chains. Per chain, in
    ``(in_force_from, id)`` order, a generation whose latest interval is
    followed by one of a lower number was rolled away from. Erased intervals
    (no generation id) are never a candidate.
    """
    chains: dict[str, list[tuple]] = {}
    for acct, rid, gid, no, start in rows:
        chains.setdefault(str(acct), []).append((start, int(rid), gid, no))
    out: set[str] = set()
    for chain in chains.values():
        chain.sort(key=lambda r: (r[0], r[1]))
        last = {str(r[2]): i for i, r in enumerate(chain) if r[2] is not None}
        for gid, i in last.items():
            if i + 1 < len(chain):
                no, nxt = chain[i][3], chain[i + 1][3]
                if no is not None and nxt is not None and int(nxt) < int(no):
                    out.add(gid)
    return out


def day(value: Any) -> str:
    """Return the market day of a stored instant (naive is UTC) or a date."""
    return market_day(value).isoformat()


def _number(raw: Any, state: Any) -> Decimal | None:
    if state != "value" or raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _sum(parts: list[Decimal | None]) -> Decimal | None:
    total = Decimal(0)
    for part in parts:
        if part is None:
            return None
        total += part
    return total


def _text(value: Decimal | None) -> str | None:
    return None if value is None else codec.decimal_text(value)


def _point(when: str, used: list[_Gen], accounts: int) -> dict[str, Any]:
    rows = [r for g in used for r in g.rows]
    mixed = len({str(r[5] or "") for r in rows}) > 1
    value = None if mixed else _sum([_number(r[1], r[2]) for r in rows])
    cost = None if mixed else _sum([_number(r[3], r[4]) for r in rows])
    partial = len(used) < accounts or any(g.completeness in UNVERIFIED for g in used)
    by_id = sorted(used, key=lambda g: g.gid)
    return {
        "snapshot_date": when,
        "lots": len(rows),
        "stocks": len({r[0] for r in rows}),
        "accounts": len(used),
        "total_cost_basis": _text(cost),
        "total_current_value": _text(value),
        "total_gain_loss": (
            None if value is None or cost is None else _text(value - cost)
        ),
        "generation_ids": [g.gid for g in by_id],
        "generation_nos": [g.no for g in by_id],
        "cache_state": "mixed_currency" if mixed else ("partial" if partial else "hit"),
    }


def series(
    rows: Iterable[dict[str, Any]],
    intervals: Iterable[tuple],
    balances_only: Iterable[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return ``(points, lineage)`` of the positions-history series.

    ``rows`` are the history rows of the session (one per generation and
    position row; ``instrument_id`` null for an empty generation),
    ``intervals`` the positions chains' interval rows and ``balances_only``
    the ids of accounts with an effective balances generation (an account
    without any positions generation then keeps every point partial).
    """
    away = rolled_away(intervals)
    gens: dict[str, _Gen] = {}
    excluded: set[str] = set()
    for row in rows:
        gid = str(row["generation_id"])
        if gid in away:
            excluded.add(gid)  # #1659: the owner rolled back from it
            continue
        gen = gens.get(gid)
        if gen is None:
            gen = gens[gid] = _Gen(
                gid,
                str(row["account_id"]),
                int(row["generation_no"]),
                day(row["valid_as_of"]),
                str(row["completeness"]),
            )
        if row["instrument_id"] is not None:
            gen.rows.append(
                (
                    str(row["instrument_id"]),
                    row["market_value"],
                    row["market_value_state"],
                    row["cost_basis_total"],
                    row["cost_basis_total_state"],
                    row["currency"],
                )
            )
    accounts = sorted({g.account for g in gens.values()})
    unpublished = {str(a) for a in balances_only} - set(accounts)
    points = []
    for when in sorted({g.day for g in gens.values()}):
        used = []
        for acct in accounts:
            dated = [g for g in gens.values() if g.account == acct and g.day <= when]
            if dated:
                used.append(max(dated, key=lambda g: (g.day, g.no)))
        points.append(_point(when, used, len(accounts) + len(unpublished)))
    lineage = {
        "as_of": points[-1]["snapshot_date"] if points else None,
        "points": len(points),
        "accounts": len(accounts) + len(unpublished),
        "generation_ids": sorted(gens),
        "rolled_back_excluded": len(excluded),
    }
    return points, lineage


__all__ = ["UNVERIFIED", "day", "rolled_away", "series"]
