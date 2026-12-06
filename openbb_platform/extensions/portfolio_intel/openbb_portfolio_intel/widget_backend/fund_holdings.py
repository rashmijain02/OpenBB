"""Advisor fund holdings (N-PORT), ETF overlap and alert rules (#1513, AC-22).

Read-only, token-gated routes for the Advisor's Portfolio Intelligence tab:

* ``GET /pi/nport`` (``pi_nport``): funds whose latest ingested SEC N-PORT
  filing (on or before ``as_of``) reports the symbol, with its weight in the
  fund. Served from the local ``sec_nport_*`` tables written by
  ``portfolio_utils.ingest_sec_nport`` (#13). The platform's
  ``etf_nport_disclosure`` route is a per-fund FMP read and cannot answer
  "which funds hold this name". Empty tables answer "no N-PORT data ingested
  yet", never an empty list or a 0.
* ``GET /pi/etf_overlap`` (``pi_etf_overlap``): pairwise weighted overlap of
  the funds held in the header's owner/account scope (AC-03 resolver). Fund
  holdings reuse the fmp_cached ``etf_holdings`` cache and then the local
  N-PORT index (the same tiers as ``etf_holdings``' look-through), read only.
  Overlap is the sum over shared names of the smaller weight. A fund without
  look-through holdings makes its pairs "unknown" with the reason, never 0.
* ``GET /pi/alert_rules`` (``pi_alert_rules``): the PI alert engine's rules
  (``analytics/alerts.py``) and their thresholds. No rule store or firing log
  exists, so "last fired" is unknown with that reason.

Token gate (#1486 pattern): 403 without or with a wrong bearer token;
"blocked" (nothing read) when the server has no token. Logs carry counts only.
"""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from fastapi import HTTPException, Request

from openbb_portfolio_intel.analytics.alerts import AlertConfig, TriggerType
from openbb_portfolio_intel.widget_backend import (
    _shared,
    account_scope as scope_params,
)
from openbb_portfolio_intel.widget_backend._app import app
from openbb_portfolio_intel.widget_backend.provenance import DataState, mark, widget

logger = logging.getLogger(__name__)

FORBIDDEN_DETAIL = "fund holdings reads require an authorized connection"
BLOCKED = "blocked: the server has no token configured"
NO_INGEST = "no N-PORT data ingested yet"
NPORT_DOWN = "the N-PORT tables are not available"
NPORT_SOURCE = "sec-nport-local"
OVERLAP_SOURCE = "etf-overlap"
RULES_SOURCE = "pi-alert-engine"
NO_FIRE_LOG = "unknown: no alert firing log is recorded for these rules"

MAX_FUNDS_PER_SYMBOL = 50
# Rows kept per fund before the amendment pick (original + amendments).
ROWS_PER_FUND = 4
MAX_OVERLAP_FUNDS = 20
# N-PORT is quarterly with a 60-day lag: a period older than this is stale.
NPORT_STALE_DAYS = 150
# A fund whose holdings cover less of it than this gives a lower bound.
FULL_COVERAGE = 0.9
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,15}$")
_FUND_TOKENS = frozenset({"ETF", "FUND", "FD", "INDEX", "SPDR", "ISHARES"})

# ---------------------------------------------------------------------------
# Token gate
# ---------------------------------------------------------------------------


def authorized(request: Request) -> bool:
    """Return True for the configured bearer token; False when none is set.

    Raises 403 when a token is configured and the request lacks it or carries
    a different one. Compared in constant time; never logged.
    """
    expected = _shared._AUTH_TOKEN  # pylint: disable=protected-access
    if not expected:
        return False
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied:
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    return True


# ---------------------------------------------------------------------------
# Data seams (read only; tests replace them)
# ---------------------------------------------------------------------------


def _query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    """Run a read query on the fmp_cached database (the N-PORT tables)."""
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_cached.utils.database import execute_query

    return list(execute_query(sql, params) or [])


def _etf_cache_rows(symbol: str) -> list[dict[str, Any]]:
    """Read holdings from the fmp_cached ``etf_holdings`` cache (last good copy)."""
    try:
        # pylint: disable=import-outside-toplevel,protected-access
        from openbb_fmp_cached.models import etf_holdings

        return list(etf_holdings._get_cached_etf_holdings(symbol, allow_stale=True))
    except Exception:  # noqa: BLE001 - a cache outage reads as "no data"
        return []


def _nport_rows(symbol: str) -> list[dict[str, Any]]:
    """Read holdings from the local N-PORT index, as ``etf_holdings`` maps them."""
    try:
        # pylint: disable=import-outside-toplevel,protected-access
        from openbb_fmp_cached.models import etf_holdings

        return list(etf_holdings._nport_index_rows(symbol))
    except Exception:  # noqa: BLE001
        return []


def _fund_map_has(symbol: str) -> bool:
    """Return True when the N-PORT fund map knows ``symbol`` as a fund."""
    try:
        # pylint: disable=import-outside-toplevel
        from openbb_sec.utils.nport_index import fund_for_ticker

        return fund_for_ticker(symbol) is not None
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _as_of_or_400(raw: str) -> date:
    if not raw.strip():
        return date.today()
    try:
        return datetime.strptime(raw.strip()[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid as_of") from exc


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _placeholders(n: int) -> str:
    return ", ".join(["%s"] * n)


# ---------------------------------------------------------------------------
# N-PORT: funds reporting a symbol
# ---------------------------------------------------------------------------


def _nport_note_row(state: str, note: str) -> list[dict[str, Any]]:
    return [
        {
            "fund": None,
            "fund_ticker": None,
            "weight_pct": None,
            "value_usd_m": None,
            "period": None,
            "state": state,
            "note": note,
        }
    ]


def _latest_rows(symbol: str, day: str) -> list[dict[str, Any]]:
    """Rows of each series' latest report date, bounded in SQL.

    The ``MAX(report_date)`` subquery keeps only the newest report date per
    series on or before ``day``; holdings are LEFT JOINed so an amendment
    that dropped the name still shows up and wins. Only series that ever
    reported ``symbol`` are considered. Values stay bound.
    """
    return _query(
        "SELECT f.series_id, f.accession_number, f.report_date, "
        "f.is_amendment, f.filing_date, h.pct_nav, h.value_usd "
        "FROM sec_nport_filings f JOIN (SELECT series_id, "
        "MAX(report_date) AS max_date FROM sec_nport_filings "
        "WHERE report_date <= %s GROUP BY series_id) m "
        "ON m.series_id = f.series_id AND m.max_date = f.report_date "
        "LEFT JOIN sec_nport_holdings h ON h.accession_number = "
        "f.accession_number AND h.ticker = %s "
        "WHERE f.series_id IN (SELECT f2.series_id FROM sec_nport_filings f2 "
        "JOIN sec_nport_holdings h2 ON h2.accession_number = "
        "f2.accession_number WHERE h2.ticker = %s AND f2.report_date <= %s) "
        "ORDER BY h.pct_nav DESC LIMIT %s",
        (day, symbol, symbol, day, MAX_FUNDS_PER_SYMBOL * ROWS_PER_FUND),
    )


def funds_holding(symbol: str, as_of: date) -> tuple[list[dict[str, Any]], str, str]:
    """Return ``(rows, state, note)`` for the funds reporting ``symbol``.

    Each fund contributes its LATEST filing on or before ``as_of``; a fund
    that sold the name before that filing is not listed.
    """
    day = as_of.isoformat()
    candidates = _latest_rows(symbol, day)
    if not candidates:
        total = _query("SELECT COUNT(*) AS n FROM sec_nport_filings")
        if not total or not int(total[0].get("n") or 0):
            return [], "unavailable", NO_INGEST
        return [], "none", f"no ingested fund reports {symbol} on or before {day}"
    # Amendments win on the same report date, then the later filing date.
    best: dict[str, tuple] = {}
    for r in candidates:
        key = (
            int(r.get("is_amendment") or 0),
            str(r.get("filing_date") or ""),
            str(r.get("accession_number") or ""),
        )
        sid = str(r["series_id"])
        if sid not in best or key > best[sid]:
            best[sid] = key
    per_series: dict[str, dict[str, Any]] = {}
    for r in candidates:
        sid = str(r["series_id"])
        if best[sid][2] != r["accession_number"] or r.get("pct_nav") is None:
            continue
        agg = per_series.setdefault(
            sid, {"pct": 0.0, "value": 0.0, "period": _day(r.get("report_date"))}
        )
        agg["pct"] += _num(r.get("pct_nav")) or 0.0
        agg["value"] += _num(r.get("value_usd")) or 0.0
    if not per_series:
        return [], "none", f"no fund's latest filing reports {symbol} on {day}"
    names = {
        str(r["series_id"]): r
        for r in _query(
            "SELECT series_id, ticker, fund_name FROM sec_nport_fund_map "  # noqa: S608  # nosec B608
            f"WHERE series_id IN ({_placeholders(len(per_series))})",
            tuple(per_series),
        )
    }
    out = []
    for sid, agg in per_series.items():
        info = names.get(sid) or {}
        period = agg["period"]
        age = (as_of - period).days if period else None
        out.append(
            {
                "fund": info.get("fund_name") or f"Series {sid}",
                "fund_ticker": info.get("ticker"),
                "weight_pct": round(agg["pct"], 4),
                "value_usd_m": round(agg["value"] / 1e6, 3),
                "period": period.isoformat() if period else None,
                "state": (
                    "stale" if age is None or age > NPORT_STALE_DAYS else "fresh"
                ),
                "note": "",
            }
        )
    out.sort(key=lambda r: (-r["weight_pct"], r["fund"]))
    return out[:MAX_FUNDS_PER_SYMBOL], "live", ""


@app.get("/pi/nport")
@widget("table")
def pi_nport(request: Request, symbol: str = "", as_of: str = "") -> list[dict]:
    """Funds reporting ``symbol`` in their latest ingested N-PORT filing (#1513)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED, source=NPORT_SOURCE)
        return _nport_note_row("unavailable", BLOCKED)
    sym = symbol.strip().upper()
    if sym and not _SYMBOL.match(sym):
        raise HTTPException(status_code=400, detail="invalid symbol")
    day = _as_of_or_400(as_of)
    if not sym:
        mark(DataState.UNAVAILABLE, "no symbol selected", source=NPORT_SOURCE)
        return _nport_note_row("unavailable", "select a symbol")
    try:
        rows, state, note = funds_holding(sym, day)
    except Exception:  # noqa: BLE001 - never leak database details
        logger.warning("N-PORT tables unavailable")
        mark(DataState.UNAVAILABLE, NPORT_DOWN, source=NPORT_SOURCE)
        return _nport_note_row("unavailable", NPORT_DOWN)
    if not rows:
        logger.info("N-PORT lookup: funds=0 state=%s", state)
        mark(DataState.UNAVAILABLE, note, source=NPORT_SOURCE)
        return _nport_note_row(state, note)
    logger.info("N-PORT lookup: funds=%d", len(rows))
    oldest = min((r["period"] for r in rows if r["period"]), default=None)
    stale = any(r["state"] == "stale" for r in rows)
    mark(
        DataState.STALE if stale else DataState.LIVE,
        f"latest ingested N-PORT filing per fund ({len(rows)} funds)",
        source=NPORT_SOURCE,
        as_of=oldest,
    )
    return rows


# ---------------------------------------------------------------------------
# ETF overlap
# ---------------------------------------------------------------------------


def _looks_like_fund(description: str) -> bool:
    tokens = set(re.split(r"[^A-Z0-9]+", description.upper()))
    return bool(tokens & _FUND_TOKENS)


def normalize_weights(rows: list[dict[str, Any]]) -> tuple[dict[str, float], str]:
    """Return ``({key: fraction}, reason)``; an empty dict means unreadable.

    Weights are percent (both sources); keyed by symbol, else CUSIP or ISIN. Duplicates are summed.
    """
    weights: dict[str, float] = {}
    for r in rows:
        key = str(r.get("symbol") or r.get("cusip") or r.get("isin") or "")
        w = _num(r.get("weight"))
        if not key.strip() or w is None or w <= 0:
            continue
        key = key.strip().upper()
        weights[key] = weights.get(key, 0.0) + w
    if sum(weights.values()) <= 0:
        return {}, "no weighted holdings"
    # Both sources report percent: always divide by 100.
    return {k: v / 100.0 for k, v in weights.items()}, ""


def pair_overlap(a: dict[str, float], b: dict[str, float]) -> tuple[float, list[str]]:
    """Weighted overlap: sum over shared names of the smaller weight.

    Returns ``(overlap_fraction, shared_keys_by_overlap_desc)``.
    """
    shared = [(k, min(a[k], b[k])) for k in a.keys() & b.keys()]
    shared.sort(key=lambda kv: (-kv[1], kv[0]))
    return sum(w for _, w in shared), [k for k, _ in shared]


class _Fund:  # pylint: disable=too-few-public-methods
    def __init__(self, symbol: str, book_weight: float) -> None:
        self.symbol = symbol
        self.book_weight = book_weight
        self.weights: dict[str, float] = {}
        self.names: dict[str, str] = {}
        self.source = ""
        self.reason = ""

    @property
    def coverage(self) -> float:
        return sum(self.weights.values())


def _load_fund(symbol: str, book_weight: float, description: str) -> _Fund | None:
    tiers: tuple[tuple[str, Callable[[str], list[dict[str, Any]]]], ...] = (
        ("etf_holdings cache", _etf_cache_rows),
        ("sec_nport index", _nport_rows),
    )
    for source, reader in tiers:
        rows = reader(symbol)
        if rows:
            fund = _Fund(symbol, book_weight)
            fund.source = source
            fund.weights, fund.reason = normalize_weights(rows)
            for r in rows:
                key = str(r.get("symbol") or r.get("cusip") or r.get("isin") or "")
                fund.names.setdefault(key.strip().upper(), str(r.get("name") or key))
            return fund
    if _looks_like_fund(description) or _fund_map_has(symbol):
        fund = _Fund(symbol, book_weight)
        fund.reason = (
            f"no look-through holdings for {symbol} "
            "(not in the ETF holdings cache or the N-PORT index)"
        )
        return fund
    return None


def _overlap_row(a: _Fund, b: _Fund) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pair": f"{a.symbol} / {b.symbol}",
        "fund_a": a.symbol,
        "fund_b": b.symbol,
        "weight_a_pct": round(a.book_weight * 100, 2),
        "weight_b_pct": round(b.book_weight * 100, 2),
        "overlap_pct": None,
        "shared": None,
        "top_shared": "",
        "source": " / ".join(s for s in (a.source, b.source) if s),
        "state": "unknown",
        "note": "",
    }
    missing = [f for f in (a, b) if not f.weights]
    if missing:
        row["note"] = "; ".join(
            f.reason or f"no look-through holdings for {f.symbol}" for f in missing
        )
        return row
    overlap, shared = pair_overlap(a.weights, b.weights)
    row.update(
        overlap_pct=round(overlap * 100, 2),
        shared=len(shared),
        top_shared=", ".join(a.names.get(k) or b.names.get(k) or k for k in shared[:3]),
        state="known",
    )
    thin = [f.symbol for f in (a, b) if f.coverage < FULL_COVERAGE]
    if thin:
        row["state"] = "partial"
        row["note"] = (
            f"holdings cover under {FULL_COVERAGE:.0%} of {', '.join(thin)}; "
            "the overlap is a lower bound"
        )
    return row


def _overlap_note(state: str, note: str) -> list[dict[str, Any]]:
    return [
        {
            "pair": None,
            "fund_a": None,
            "fund_b": None,
            "weight_a_pct": None,
            "weight_b_pct": None,
            "overlap_pct": None,
            "shared": None,
            "top_shared": "",
            "source": "",
            "state": state,
            "note": note,
        }
    ]


@app.get("/pi/etf_overlap")
@widget("table")
def pi_etf_overlap(request: Request, owner: str = "", account: str = "") -> list[dict]:
    """Pairwise weighted overlap of the scope's held funds (#1513)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED, source=OVERLAP_SOURCE)
        return _overlap_note("unavailable", BLOCKED)
    scope_params.validate_scope_params("demo", owner, account)
    if not (owner.strip() or account.strip()):
        mark(DataState.UNAVAILABLE, scope_params.NOT_SELECTED, source=OVERLAP_SOURCE)
        return _overlap_note("unavailable", scope_params.NOT_SELECTED)
    scope = scope_params.resolve_scope(request, "demo", owner, account)
    if scope.weights is None:
        scope.mark_none()
        return _overlap_note("unavailable", scope.reason)
    funds = [
        f
        for f in (
            _load_fund(sym, weight, desc) for sym, desc, weight in scope.weights.weights
        )
        if f is not None
    ]
    truncated = max(0, len(funds) - MAX_OVERLAP_FUNDS)
    funds = funds[:MAX_OVERLAP_FUNDS]
    logger.info(
        "etf overlap: funds=%d with_holdings=%d truncated=%d",
        len(funds),
        sum(bool(f.weights) for f in funds),
        truncated,
    )
    if len(funds) < 2:
        scope.mark_real(note="fewer than two held funds")
        return _overlap_note(
            "none",
            f"the selected scope holds {len(funds)} fund(s); overlap needs two",
        )
    rows = [_overlap_row(a, b) for i, a in enumerate(funds) for b in funds[i + 1 :]]
    rows.sort(
        key=lambda r: (r["overlap_pct"] is None, -(r["overlap_pct"] or 0), r["pair"])
    )
    unknown = sum(r["overlap_pct"] is None for r in rows)
    note = (
        f"{unknown} of {len(rows)} pairs unknown (no look-through holdings)"
        if unknown
        else ""
    )
    if truncated:
        note = "; ".join(n for n in (note, f"{truncated} smaller funds left out") if n)
    scope.mark_real(
        state=DataState.PARTIAL if unknown or truncated else None, note=note
    )
    return rows


# ---------------------------------------------------------------------------
# Alert rules (read only)
# ---------------------------------------------------------------------------

_RULE_LABELS: dict[TriggerType, tuple[str, str]] = {
    TriggerType.EARNINGS_UPCOMING: ("Earnings upcoming", "held names"),
    TriggerType.EX_DIV_UPCOMING: ("Ex-dividend upcoming", "held names"),
    TriggerType.INSIDER_OPEN_MARKET_BUY: ("Insider open-market buy", "held names"),
    TriggerType.FORM_8K_FOR_HELD: ("8-K filed", "held names"),
    TriggerType.ANALYST_DOWNGRADE_TOP10: ("Analyst downgrade", "top holdings"),
    TriggerType.PAPER_TRADING_EVENT: ("Paper fill or rejection", "paper ledger"),
}


def _threshold(trigger: TriggerType, cfg: AlertConfig) -> str:
    texts = {
        TriggerType.EARNINGS_UPCOMING: f"within {cfg.upcoming_days} days",
        TriggerType.EX_DIV_UPCOMING: f"within {cfg.upcoming_days} days",
        TriggerType.INSIDER_OPEN_MARKET_BUY: (
            f"open-market buy >= ${cfg.insider_buy_min_usd:,.0f}"
        ),
        TriggerType.FORM_8K_FOR_HELD: f"filed in the last {cfg.lookback_days} days",
        TriggerType.ANALYST_DOWNGRADE_TOP10: (
            f"top {cfg.top_n} holdings, last {cfg.lookback_days} days"
        ),
        TriggerType.PAPER_TRADING_EVENT: f"last {cfg.lookback_days} days",
    }
    return texts[trigger]


@app.get("/pi/alert_rules")
@widget("table")
def pi_alert_rules(request: Request) -> list[dict]:
    """List the PI alert engine's rules and thresholds, read only (#1513)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED, source=RULES_SOURCE)
        return [{"rule_id": None, "state": "unavailable", "note": BLOCKED}]
    cfg = AlertConfig()
    rows = []
    for trigger in TriggerType:
        label, scope = _RULE_LABELS[trigger]
        rows.append(
            {
                "rule_id": trigger.value,
                "rule": label,
                "scope": scope,
                "threshold": _threshold(trigger, cfg),
                "enabled": "yes" if trigger in cfg.enabled else "no",
                "last_fired": None,
                "last_fired_state": "unknown",
                "state": "configured",
                "note": NO_FIRE_LOG,
            }
        )
    logger.info("alert rules listed: rules=%d", len(rows))
    mark(
        DataState.LIVE,
        "alert engine defaults (analytics/alerts.py); no rule store or firing log",
        source=RULES_SOURCE,
    )
    return rows
