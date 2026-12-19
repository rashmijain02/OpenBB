"""Canonical source for the ``portfolio_*`` widgets (#1624, FS-032, #1729).

**Canonical by default (#1729).** ``PORTFOLIO_WIDGETS_CANONICAL`` has the same
modes and fail-closed parsing as the advisor flag
(``IMPORT_WIZARD_ADVISOR_CANONICAL``, #1692):

* unset or ``auto`` (the default): canonical whenever any ``PDP_PORTFOLIO_DB_*``
  or ``PDP_READ_API_OWNER_ID`` setting is present; present but incomplete is a
  503 (names only), never a fallback. None present: the legacy tables answer,
  their rows labelled ``cache_state`` ``not_configured`` with the warning
  ``canonical_not_configured``, as the advisor labels them (#1771);
* ``1``/``true``/``yes``/``on``: canonical required (missing settings: 503);
* ``0``/``false``/``no``/``off``/``legacy``: the legacy fallback, exactly as
  before #1624: every ``/portfolio/*`` route answers from the legacy
  ``Portfolio_Positions`` and ``portfolio_basket`` tables, and nothing here is
  imported;
* any other value is read as ``on`` (fail closed).

Canonical, the seven ``portfolio_*`` widgets read the **accepted canonical
generations** of ``openbb_portfolio`` instead, through the PM reader of #1573
(:meth:`portfolio_utils.pm.canonical.CanonicalPositions.read_with`), in ONE
read-only consistent-snapshot transaction as the restricted ``pdp_reader``
(``PDP_PORTFOLIO_DB_*``, owner ``PDP_READ_API_OWNER_ID``; no new grant):

* **Holdings** (positions, summary, allocation, cost basis, tax summary,
  performance) come from ``compat_portfolio_positions``: the effective
  positions generation of each account, dated on or before the as-of (the
  New York market day; today when no snapshot date is given). A value whose
  state is not ``value`` is ``None``, never 0; a total with any unknown part
  is ``None``; with more than one currency in the read no total is summed.
  Totals are holdings only, as the legacy basket's were: a cash balance
  published as a ``balances`` generation is not added (the coverage says
  ``cash`` per account).
* **History** (snapshots) reads every accepted positions generation, the
  superseded ones too (``effective_marker = 1`` or ``superseded_at`` set). A
  point is a market day on which a generation was dated; its totals use, per
  account, the latest generation dated on or before that day, and it is
  labelled with those generation ids. A point before an account's first
  generation, or that uses a ``partial`` / ``legacy_unverified`` generation, is
  ``partial``; so is every point while an account the read covers (balances
  only) has no positions generation at all.
* **Rolled-away generations are left out (#1659).** A generation the owner
  rolled back *from* feeds no point: per account, its latest in-force
  interval (``canonical_generation_intervals``, #1643) was followed by one of
  a lower generation number (an owner rollback; publishers never move back,
  and an erasure restore only follows an erased interval). A generation put
  back in force later is shown again. A chain with no interval yet (backfill
  not applied) keeps the business-date rule. The lineage counts the excluded
  generations (``rolled_back_excluded``), never names them; it counts only
  generations history would otherwise have listed (never those of an
  ``excluded``-lifecycle account).
* **Lineage and privacy.** Every row carries ``source``, ``as_of``,
  ``cache_state`` and ``privacy_classification: private_no_model``; the first
  row carries ``provenance`` (coverage per masked account, generation ids, no
  amounts). An empty read answers one status row, never a silent ``[]``. The
  widgets set ``disableRetrievalForCopilot``; every route answers 403 without
  the owner token, and the Portfolio MCP composition withholds these routes
  while the flag is on (a static capability policy cannot follow a runtime
  flag, so the flag-off MCP inventory is unchanged).
* **Dropdown options (#1771)** follow the same flag: accounts are the
  account names of the current read's lots, snapshot dates the days of its
  effective generations (newest first), owners none (the owner filter is
  refused). Without the owner token they answer as before (403 or ``[]``).
* **Fail closed.** Enabled but misconfigured, or a store that is unavailable
  or changed mid-read (``conflict``), is :class:`CanonicalUnavailable` (503,
  names only), never a fallback to the legacy tables.

``portfolio_utils`` is not a declared dependency of this package: it is
imported only when the flag is on (the Docker image installs both).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd

LOG = logging.getLogger("openbb_portfolio")

ENABLE_ENV = "PORTFOLIO_WIDGETS_CANONICAL"
MODE_AUTO, MODE_ON, MODE_LEGACY = "auto", "on", "legacy"
_LEGACY = frozenset({"0", "false", "no", "off", "legacy"})
#: Settings whose presence turns the default (``auto``) mode canonical. This
#: package does not import ``portfolio_utils`` when the flag is off, so the
#: names are listed here; a test pins them equal to the advisor reader's.
CONFIG_ENVS = (
    "PDP_READ_API_OWNER_ID",
    *(
        "PDP_PORTFOLIO_DB_" + n
        for n in ("HOST", "PORT", "USER", "PASSWORD", "NAME", "TLS", "TLS_CA")
    ),
)
#: Pinned equal to ``portfolio_utils.ai_privacy`` by a test.
CLASSIFICATION_KEY = "privacy_classification"
PRIVATE_NO_MODEL = "private_no_model"
NO_HISTORICAL_SNAPSHOT = "no_historical_snapshot"
#: The advisor's default-fallback label (#1692), pinned equal by a test.
NOT_CONFIGURED = "not_configured"
NOT_CONFIGURED_WARNING = "canonical_not_configured"
NOT_CONFIGURED_MESSAGE = "Canonical source not configured: showing the legacy register."
WIDGET_IDS = (
    "portfolio_positions",
    "portfolio_summary",
    "portfolio_allocation",
    "portfolio_cost_basis",
    "portfolio_tax_summary",
    "portfolio_performance",
    "portfolio_snapshots",
)
_UNVERIFIED = frozenset({"partial", "legacy_unverified"})
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# S608: fixed text; the owner id is the only %s parameter.
_LOTS_SQL = (  # noqa: S608
    "SELECT generation_id, account_name, symbol, description, quantity, "
    "quantity_state, avg_cost_basis, avg_cost_basis_state, cost_basis_total, "
    "cost_basis_total_state, current_value, current_value_state, currency, "
    "term, acquired, share_source, snapshot_date "
    "FROM compat_portfolio_positions WHERE owner_id = %s"
)
_HISTORY_SQL = (  # noqa: S608
    "SELECT g.id, g.account_id, g.generation_no, s.valid_as_of, s.completeness, "
    "COALESCE(a.legacy_label, a.masked_label), p.instrument_id, p.market_value, "
    "p.market_value_state, p.cost_basis_total, "
    "p.cost_basis_total_state, p.currency "
    "FROM canonical_generations g JOIN account_snapshots s "
    "ON s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "JOIN accounts a ON a.owner_id = g.owner_id AND a.id = g.account_id "
    "LEFT JOIN position_snapshots p "
    "ON p.owner_id = g.owner_id AND p.snapshot_id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.resource = 'positions' "
    "AND (g.effective_marker = 1 OR g.superseded_at IS NOT NULL) "
    "AND a.lifecycle <> 'excluded'"
)
# #1659: the positions chains' in-force intervals (ids, numbers, instants).
_INTERVALS_SQL = (  # noqa: S608
    "SELECT account_id, id, generation_id, generation_no, in_force_from "
    "FROM canonical_generation_intervals WHERE owner_id = %s "
    "AND resource = 'positions'"
)
_LOT_COLUMNS = (
    "generation_id",
    "account_name",
    "symbol",
    "description",
    "quantity",
    "avg_cost_basis",
    "cost_basis_total",
    "current_value",
    "currency",
    "term",
    "acquired",
    "share_source",
    "snapshot_date",
)


class CanonicalUnavailable(RuntimeError):
    """The canonical source is on but cannot answer (message: names only)."""


class CanonicalRequestError(ValueError):
    """A request the canonical source cannot answer honestly (422)."""


@dataclass
class Read:
    """Lots of the effective generations plus the read's lineage."""

    lots: pd.DataFrame
    lineage: dict[str, Any] = field(default_factory=dict)

    @property
    def mixed_currency(self) -> bool:
        """True when no total may be summed (more than one currency)."""
        return self.lineage.get("cache_state") == "mixed_currency"


def mode(env: Mapping[str, str] | None = None) -> str:
    """Return ``auto`` (unset, the default), ``on`` or ``legacy``.

    An unrecognised value is ``on``: fail closed (503 when not configured),
    never a silent legacy answer.
    """
    env = os.environ if env is None else env
    value = (env.get(ENABLE_ENV) or "").strip().lower()
    if value in ("", MODE_AUTO):
        return MODE_AUTO
    return MODE_LEGACY if value in _LEGACY else MODE_ON


def configured(env: Mapping[str, str] | None = None) -> bool:
    """Return True when any canonical setting is present (names only)."""
    env = os.environ if env is None else env
    return any((env.get(name) or "").strip() for name in CONFIG_ENVS)


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when the widgets serve canonical generations (#1729).

    ``auto`` (the default) is canonical whenever any PDP setting is present;
    present but incomplete then fails closed (503), never legacy.
    """
    env = os.environ if env is None else env
    found = mode(env)
    return found == MODE_ON or (found == MODE_AUTO and configured(env))


def _pm():
    # Lazy: only an enabled flag needs portfolio_utils (see the module docstring).
    try:
        from portfolio_utils.pm import (  # pylint: disable=import-outside-toplevel
            canonical as pm_canonical,
        )
    except ImportError as exc:
        raise CanonicalUnavailable("portfolio_utils is not installed") from exc
    return pm_canonical


def _source(env: Mapping[str, str] | None):
    pm = _pm()
    env = os.environ if env is None else env
    try:
        source = pm.from_env({**env, pm.ENABLE_ENV: "1"})
    except pm.CanonicalConfigError as exc:
        raise CanonicalUnavailable(str(exc)) from None
    assert source is not None  # noqa: S101  # enabled above
    return source


def _today() -> str:
    from portfolio_utils.import_wizard.account_value import (  # pylint: disable=import-outside-toplevel
        market_day,
    )

    return market_day(datetime.now(timezone.utc)).isoformat()


def bound(snapshot_date: str | None) -> str:
    """Return the as-of market day: ``snapshot_date`` or today (New York)."""
    text = (snapshot_date or "").strip()
    if not text:
        return _today()
    if not _DATE.match(text):
        raise CanonicalRequestError("snapshot_date must be YYYY-MM-DD")
    return text


def _day(value: Any) -> str:
    # the PM reader's market-day rule, reused (one definition, #1573)
    return _pm()._day(value)  # pylint: disable=protected-access


def _number(raw: Any, state: Any) -> Decimal | None:
    """Return a canonical ``(value, state)`` pair's value; else unknown (None)."""
    if state != "value" or raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _float(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _state(prov: Any) -> str:
    if prov.cache_state == "miss" and prov.excluded_after_as_of:
        return NO_HISTORICAL_SNAPSHOT
    return str(prov.cache_state)


def read(
    snapshot_date: str | None = None, env: Mapping[str, str] | None = None
) -> Read:
    """Lots of the effective generations dated on or before the as-of."""
    at = bound(snapshot_date)
    got, extra = _source(env).read_with(at, (_LOTS_SQL,))
    prov = got.provenance
    if prov.cache_state in ("unavailable", "conflict"):
        raise CanonicalUnavailable(f"canonical holdings {prov.cache_state}")
    rows = extra[0] if extra else []
    lots: list[dict[str, Any]] = []
    for row in rows:
        gid, acct, sym, desc, qty, qty_s, avg, avg_s, cost, cost_s, val, val_s = row[
            :12
        ]
        ccy, term, acquired, share_source, day = row[12:17]
        if _day(day) > at:
            continue  # a generation dated after the as-of is not shown
        cost_n, val_n = _number(cost, cost_s), _number(val, val_s)
        lots.append(
            {
                "generation_id": str(gid),
                "account_name": str(acct or ""),
                "symbol": str(sym or ""),
                "description": str(desc or ""),
                "quantity": _float(_number(qty, qty_s)),
                "avg_cost_basis": _float(_number(avg, avg_s)),
                "cost_basis_total": _float(cost_n),
                "current_value": _float(val_n),
                "total_gain_loss": (
                    None if cost_n is None or val_n is None else float(val_n - cost_n)
                ),
                "currency": str(ccy or ""),
                "term": str(term or ""),
                "acquired": None if acquired is None else str(acquired)[:10],
                "share_source": str(share_source or ""),
                "snapshot_date": _day(day),
            }
        )
    frame = pd.DataFrame(lots, columns=[*_LOT_COLUMNS, "total_gain_loss"])
    lineage = {
        "source": prov.source,
        "as_of": prov.as_of,
        "cache_state": _state(prov),
        "coverage": [dict(c) for c in prov.coverage],
        "generation_ids": sorted({str(r["generation_id"]) for r in lots}),
        CLASSIFICATION_KEY: PRIVATE_NO_MODEL,
    }
    LOG.info(
        "portfolio canonical: %d lot(s), %d account(s), %s",
        len(lots),
        len(prov.coverage),
        lineage["cache_state"],
    )
    return Read(frame, lineage)


# -- views ------------------------------------------------------------------------------
def _total(series: pd.Series) -> float | None:
    """Sum, or ``None`` when any part is unknown (unknown is never zero)."""
    if series.isna().any():
        return None
    return round(float(series.sum()), 2)


def _pct(gain: Any, cost: Any) -> float | None:
    if gain is None or cost is None or pd.isna(gain) or pd.isna(cost) or not cost:
        return None
    return round(float(gain) / float(cost) * 100, 2)


def _filtered(
    got: Read,
    account: str | None = None,
    owner: str | None = None,
    symbol: str | None = None,
) -> pd.DataFrame:
    if (owner or "").strip():
        # canonical accounts carry no owner: never answer as if they matched
        raise CanonicalRequestError("the owner filter is not available here")
    df = got.lots
    if account:
        df = df[df["account_name"] == account]
    if symbol:
        df = df[df["symbol"] == symbol]
    return df


def _grouped(df: pd.DataFrame, keys: list[str], **named) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    # currency is always a key: a total never spans two currencies
    out = df.groupby(keys, as_index=False, dropna=False).agg(**named)
    cost = "total_cost_basis"
    out["pct_return"] = [
        _pct(g, c) for g, c in zip(out["total_gain_loss"], out[cost], strict=True)
    ]
    return out


def positions(got: Read, account=None, owner=None) -> pd.DataFrame:
    """Lots, largest current value first (unknown values last)."""
    df = _filtered(got, account=account, owner=owner).copy()
    df["pct_gain_loss"] = [
        _pct(g, c)
        for g, c in zip(df["total_gain_loss"], df["cost_basis_total"], strict=True)
    ]
    return df.sort_values("current_value", ascending=False, na_position="last")


def cost_basis(got: Read, symbol=None, account=None) -> pd.DataFrame:
    """Per-lot cost basis, by symbol then acquisition date."""
    df = positions(got, account=account)
    df = df[df["symbol"] == symbol] if symbol else df
    return df.sort_values(["symbol", "acquired"], na_position="last")


def allocation(got: Read, owner=None) -> pd.DataFrame:
    """Per-account symbol count, totals and return."""
    df = _filtered(got, owner=owner)
    out = _grouped(
        df,
        ["account_name", "currency"],
        num_symbols=("symbol", "nunique"),
        total_value=("current_value", _total),
        total_cost_basis=("cost_basis_total", _total),
        total_gain_loss=("total_gain_loss", _total),
    )
    if out.empty:
        return out
    return out.sort_values("total_value", ascending=False, na_position="last")


def tax_summary(got: Read, owner=None) -> pd.DataFrame:
    """Short- vs long-term totals per account (lots without a term left out)."""
    df = _filtered(got, owner=owner)
    df = df[df["term"].astype(str).str.strip() != ""]
    out = _grouped(
        df,
        ["account_name", "term", "currency"],
        num_lots=("symbol", "count"),
        total_quantity=("quantity", _total),
        total_cost_basis=("cost_basis_total", _total),
        total_current_value=("current_value", _total),
        total_gain_loss=("total_gain_loss", _total),
    )
    return out if out.empty else out.sort_values(["account_name", "term"])


def summary(got: Read, symbol=None) -> pd.DataFrame:
    """Per-symbol totals and weight in the read's total (``None`` when unknown)."""
    df = _filtered(got, symbol=symbol)
    out = _grouped(
        df,
        ["symbol", "currency"],
        description=("description", "first"),
        total_quantity=("quantity", _total),
        total_cost_basis=("cost_basis_total", _total),
        total_current_value=("current_value", _total),
        total_gain_loss=("total_gain_loss", _total),
    )
    if out.empty:
        return out
    whole = None if got.mixed_currency else _total(got.lots["current_value"])
    out["portfolio_weight_pct"] = [
        (
            None
            if whole in (None, 0) or v is None or pd.isna(v)
            else round(v / whole * 100, 2)
        )
        for v in out["total_current_value"]
    ]
    return out.sort_values("portfolio_weight_pct", ascending=False, na_position="last")


def performance(got: Read) -> pd.DataFrame:
    """Symbols by return, best first (unknown returns last)."""
    out = summary(got)
    return (
        out
        if out.empty
        else out.sort_values("pct_return", ascending=False, na_position="last")
    )


# -- history over superseded generations -------------------------------------------------
@dataclass
class _Gen:
    gid: str
    account: str
    no: Any
    day: str
    completeness: str
    label: str = ""  # masked, as in the read's coverage
    rows: list[tuple] = field(default_factory=list)


def rolled_away(rows: list[tuple]) -> set[str]:
    """Return the generation ids the owner rolled back from, not put back (#1659).

    ``rows`` are ``(account_id, id, generation_id, generation_no,
    in_force_from)`` interval rows of the positions chains. Per chain, in
    ``(in_force_from, id)`` order, a generation whose latest interval is
    followed by one of a lower number was rolled away from. Erased intervals
    (no generation id) only ever follow; they are never a candidate.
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


def history(env: Mapping[str, str] | None = None) -> tuple[list[dict], dict]:
    """Points per generation day over every accepted positions generation."""
    got, extra = _source(env).read_with(_today(), (_HISTORY_SQL, _INTERVALS_SQL))
    prov = got.provenance
    if prov.cache_state in ("unavailable", "conflict"):
        raise CanonicalUnavailable(f"canonical history {prov.cache_state}")
    gens: dict[str, _Gen] = {}
    mask = _pm().mask_label
    away = rolled_away(extra[1]) if len(extra) > 1 else set()
    # #1775: count only generations history would have listed (the intervals
    # also cover excluded-lifecycle accounts the history query leaves out)
    skipped: set[str] = set()
    for gid, acct, no, valid, comp, name, iid, *values in extra[0] if extra else []:
        if str(gid) in away:
            skipped.add(str(gid))
            continue  # #1659: the owner rolled back from it
        gen = gens.setdefault(
            str(gid),
            _Gen(
                str(gid), str(acct), no, _day(valid), str(comp), mask(name or "") or ""
            ),
        )
        if iid is not None:
            gen.rows.append((str(iid), *values))
    accounts = sorted({g.account for g in gens.values()})
    # an account the read covers (e.g. balances only) with no positions
    # generation is missing from every point: never a complete total
    published = {g.label for g in gens.values()}
    unpublished = {
        str(c.get("account"))
        for c in prov.coverage
        if "generation_no" not in c and str(c.get("account")) not in published
    }
    points = []
    for day in sorted({g.day for g in gens.values()}):
        used = []
        for acct in accounts:
            dated = [g for g in gens.values() if g.account == acct and g.day <= day]
            if dated:
                used.append(max(dated, key=lambda g: (g.day, int(g.no or 0))))
        points.append(_point(day, used, len(accounts) + len(unpublished)))
    lineage = {
        "source": prov.source,
        "as_of": points[-1]["snapshot_date"] if points else None,
        "cache_state": "hit" if points else "miss",
        "coverage": [dict(c) for c in prov.coverage],
        "generation_ids": sorted(gens),
        "rolled_back_excluded": len(skipped),
        CLASSIFICATION_KEY: PRIVATE_NO_MODEL,
    }
    if any(p["cache_state"] != "hit" for p in points):
        lineage["cache_state"] = "partial"
    LOG.info("portfolio canonical history: %d point(s)", len(points))
    return points, lineage


def _exact_sum(parts: list[Decimal | None]) -> Decimal | None:
    """Exact sum; None when any part is unknown (never counted as 0)."""
    total = Decimal(0)
    for part in parts:
        if part is None:
            return None
        total += part
    return total


def _point(day: str, used: list[_Gen], accounts: int) -> dict[str, Any]:
    rows = [r for g in used for r in g.rows]
    currencies = {str(r[5] or "") for r in rows}
    values = [_number(r[1], r[2]) for r in rows]
    costs = [_number(r[3], r[4]) for r in rows]
    mixed = len(currencies) > 1
    value = None if mixed else _exact_sum(values)
    cost = None if mixed else _exact_sum(costs)
    partial = len(used) < accounts or any(g.completeness in _UNVERIFIED for g in used)
    return {
        "snapshot_date": day,
        "lots": len(rows),
        "stocks": len({r[0] for r in rows}),
        "accounts": len(used),
        "total_cost_basis": _float(cost),
        "total_current_value": _float(value),
        "total_gain_loss": (
            None if value is None or cost is None else float(value - cost)
        ),
        "generation_ids": ", ".join(sorted(g.gid for g in used)),
        "generation_nos": ", ".join(
            str(g.no) for g in sorted(used, key=lambda g: g.gid)
        ),
        "cache_state": "mixed_currency" if mixed else ("partial" if partial else "hit"),
    }


# -- payload lineage --------------------------------------------------------------------
def label(records: list[dict[str, Any]], lineage: dict[str, Any]) -> list[dict]:
    """Stamp each row with source/as-of/state/classification; first: provenance.

    An empty read answers one status row (never a silent ``[]``).
    """
    stamp = {
        "source": lineage.get("source"),
        "as_of": lineage.get("as_of"),
        "cache_state": lineage.get("cache_state"),
    }
    # a history point keeps its own state; the classification always wins
    private = {CLASSIFICATION_KEY: PRIVATE_NO_MODEL}
    out = [{**stamp, **row, **private} for row in records] or [{**stamp, **private}]
    out[0]["provenance"] = dict(lineage)
    return out


def fallback_rows(
    rows: list[dict[str, Any]], env: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Label legacy rows ``not_configured`` in ``auto`` mode with no PDP setting.

    The advisor's default-fallback label (#1692, #1771). Explicit ``legacy``
    rows are unchanged; the rows are not stamped ``private_no_model``.
    """
    env = os.environ if env is None else env
    if mode(env) != MODE_AUTO or configured(env):
        return rows
    stamp = {
        "cache_state": NOT_CONFIGURED,
        "warnings": NOT_CONFIGURED_WARNING,
        "state_message": NOT_CONFIGURED_MESSAGE,
    }
    return [{**row, **stamp} for row in rows]


# -- widget dropdown options (#1771) ----------------------------------------------------
def account_options(env: Mapping[str, str] | None = None) -> list[str]:
    """Account names the holdings widgets filter on: the read's lots, as of today."""
    got = read(None, env)
    return sorted({str(a) for a in got.lots["account_name"] if a})


def owner_options(env: Mapping[str, str] | None = None) -> list[str]:
    """No options: canonical accounts carry no owner (the owner filter is a 422).

    The store is still read, so an unavailable source fails closed (503)
    exactly as the data routes do.
    """
    read(None, env)
    return []


def snapshot_date_options(env: Mapping[str, str] | None = None) -> list[str]:
    """Days of the effective generations, newest first (each has a snapshot).

    A superseded generation's day is a history point but not a holdings
    as-of: the holdings read only effective generations.
    """
    got = read(None, env)
    return sorted({str(d) for d in got.lots["snapshot_date"] if d}, reverse=True)


def manifest_controls(widgets: dict[str, Any]) -> dict[str, Any]:
    """With the flag on, the ``portfolio_*`` widgets disable AI retrieval."""
    if not enabled():
        return widgets
    out = dict(widgets)
    for wid in WIDGET_IDS:
        if wid in out:
            out[wid] = {**out[wid], "disableRetrievalForCopilot": True}
    return out


__all__ = [
    "ENABLE_ENV",
    "WIDGET_IDS",
    "CanonicalRequestError",
    "CanonicalUnavailable",
    "Read",
    "account_options",
    "allocation",
    "bound",
    "cost_basis",
    "enabled",
    "fallback_rows",
    "history",
    "label",
    "manifest_controls",
    "owner_options",
    "performance",
    "positions",
    "read",
    "snapshot_date_options",
    "summary",
    "tax_summary",
]
