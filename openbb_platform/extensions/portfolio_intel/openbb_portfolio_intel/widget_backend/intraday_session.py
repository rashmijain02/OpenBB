"""Intraday paper session views (#1511, AC-20).

Read-only, token-gated widget routes over the fmp_trading intraday session
journal (``<journal root>/s%Y%m%d%H%M%S.ndjson``, written by
``IntradaySession``) and the persisted alert store (``alerts.json``). Paper
only: no route here places, prepares or cancels an order.

* ``GET /tt/intraday/positions`` (``id_positions``): open paper positions
  folded from the session's fills (net quantity, average entry). Bracket
  stop/target prices are not journaled by the session, so they are shown
  as unknown, never invented.
* ``GET /tt/intraday/alerts`` (``id_alerts_mgr``): the alert store joined
  with the session's journaled alert firings.
* ``GET /tt/intraday/gates`` (``id_risk_gates``): the RiskManager gates
  G1..G8 (and GX) with the session's vetoes and the last veto reason, which
  carries the gate's value (e.g. G6 notional vs cap).
* ``GET /tt/intraday/eod`` (``id_eod``): the session summary (fills, orders,
  vetoes by gate, alerts, realized P&L rebuilt from fills).
* ``GET /tt/intraday/sectors`` (``id_sector_counts``): open positions per
  sector against the G5 cap. Sectors are not journaled, so open symbols show
  an unknown sector; G5 vetoes carry the exact sector count at the cap.
* ``GET /tt/intraday/cooldowns`` (``ti_risk_cooldowns``): G4 cooldowns
  rebuilt from journaled stop-out fills, and the session caps in force.

The session is the newest journal on or before ``as_of`` (default: today).
An older session is ``stale``; no journal is ``unavailable``; unknown values
stay ``None``/"unknown", never 0. Logs carry counts only.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from openbb_portfolio_intel.widget_backend import _shared
from openbb_portfolio_intel.widget_backend._app import app
from openbb_portfolio_intel.widget_backend.provenance import DataState, mark, widget

logger = logging.getLogger(__name__)

SOURCE = "intraday-session"
FORBIDDEN_DETAIL = "intraday session views require an authorized connection"
BLOCKED_REASON = "blocked: the server has no token configured"
JOURNAL_ROOT_ENV = "PI_INTRADAY_JOURNAL_ROOT"
NO_SESSION = "no intraday paper session journal"
NOT_INSTALLED = "the fmp_trading session journal reader is not installed"
SESSION_RE = re.compile(r"^s(\d{8})\d{6}$")
#: Event types the views read (ticks are skipped; they dominate the file).
EVENT_TYPES = ["session_start", "order", "fill", "veto", "alert", "session_end"]
LONG_SIDES = frozenset({"buy", "buy_to_cover"})
SHORT_SIDES = frozenset({"sell", "sell_short"})
BRACKET_UNKNOWN = "unknown: bracket legs are not journaled by the session"
GATES = (
    ("G1", "flat_by_close", "no new opens after {flat_by_close_time_et} ET"),
    ("G2", "max_open_positions", "at most {max_open_positions} open positions"),
    ("G3", "day_dd_pct_breach", "day drawdown above {day_dd_pct}%"),
    ("G4", "per_symbol_cooldown", "{cooldown_after_stopout_min} min after a stopout"),
    ("G5", "sector_cap", "at most {max_positions_per_sector} per sector"),
    ("G6", "max_position_size", "position ≤ {max_position_size_pct_equity}% of equity"),
    (
        "G7",
        "total_notional_cap",
        "total notional ≤ {max_notional_pct_equity}% of equity",
    ),
    ("G8", "duplicate_position", "no second entry on a held symbol"),
)
TWO = Decimal("0.01")


# ---------------------------------------------------------------------------
# Token gate (#1486 pattern, on PI_WIDGET_BACKEND_TOKEN)
# ---------------------------------------------------------------------------


def authorized(request: Request) -> bool:
    """Return True for the configured bearer token; False when none is set.

    Raises 403 when a token is configured and the request lacks it or
    carries a different one. Compared in constant time; never logged.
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
# Sources
# ---------------------------------------------------------------------------


def journal_root() -> Path:
    """Return the fmp_trading journal directory (``PI_INTRADAY_JOURNAL_ROOT`` overrides)."""
    override = os.environ.get(JOURNAL_ROOT_ENV, "").strip()
    if override:
        return Path(override)
    return Path.home() / ".openbb_platform" / "fmp_trading" / "journals"


def alerts_path() -> Path:
    """Return the fmp_trading alert store (same resolution as the ``alert`` CLI)."""
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_trading.cli.alert_cmd import state_file

    return state_file()


@dataclass
class Session:
    """One recorded session: id, trading date and its non-tick events."""

    session_id: str
    day: date
    events: list[Any]
    stale: bool

    @property
    def ended(self) -> bool:
        """True once the journal holds a ``session_end`` event."""
        return any(e.event_type == "session_end" for e in self.events)

    def of(self, event_type: str) -> list[dict[str, Any]]:
        """Payloads of one event type, in journal order."""
        return [e.payload or {} for e in self.events if e.event_type == event_type]


def _as_of(raw: str) -> date:
    if not raw:
        return datetime.now(timezone.utc).date()
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="as_of must be YYYY-MM-DD") from exc


def load_session(as_of: date) -> tuple[Session | None, str]:
    """Newest session journal on or before ``as_of``; ``(None, reason)`` if none."""
    # pylint: disable=import-outside-toplevel
    try:
        from openbb_core_journal import JournalReader
        from openbb_fmp_trading.reporting.journal_reader import session_journal_path
    except ImportError:
        return None, NOT_INSTALLED
    root = journal_root()
    if not root.is_dir():
        return None, NO_SESSION
    found: list[tuple[date, str]] = []
    for path in root.glob("s*.ndjson"):
        match = SESSION_RE.match(path.stem)
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        if day <= as_of:
            found.append((day, path.stem))
    if not found:
        return None, f"{NO_SESSION} on or before {as_of.isoformat()}"
    day, sid = max(found)
    try:
        path = session_journal_path(sid, root=root)
        events = list(JournalReader(path).stream(event_types=EVENT_TYPES))
    except (OSError, ValueError) as exc:
        logger.warning("intraday: journal unreadable (%s)", type(exc).__name__)
        return None, "the session journal is unreadable"
    logger.info("intraday: session events=%d", len(events))
    return Session(sid, day, events, stale=day < as_of), ""


def _mark(session: Session) -> None:
    if session.stale:
        mark(
            DataState.STALE,
            f"latest paper session is {session.day.isoformat()}",
            source=SOURCE,
            as_of=session.day.isoformat(),
        )
    else:
        mark(
            DataState.LIVE,
            "intraday session journal",
            source=SOURCE,
            as_of=session.day.isoformat(),
        )


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


# ---------------------------------------------------------------------------
# Fill fold (positions and realized P&L)
# ---------------------------------------------------------------------------


@dataclass
class Position:
    """A signed net position and its average entry price."""

    qty: Decimal = Decimal(0)
    avg: Decimal = Decimal(0)


@dataclass
class Book:
    """Positions and realized P&L rebuilt from fills (average-cost)."""

    positions: dict[str, Position] = field(default_factory=dict)
    realized: Decimal = Decimal(0)
    fills: int = 0
    unbooked: int = 0


def fold_fills(fills: list[dict[str, Any]]) -> Book:
    """Fold fill payloads into net positions and realized P&L (average cost).

    A fill without a known side, a quantity or a price is counted as
    ``unbooked`` and never guessed.
    """
    book = Book()
    for fill in fills:
        book.fills += 1
        symbol, side = fill.get("symbol"), fill.get("side")
        qty, price = _dec(fill.get("fill_qty")), _dec(fill.get("fill_price"))
        if (
            not isinstance(symbol, str)
            or side not in LONG_SIDES | SHORT_SIDES
            or qty is None
            or price is None
            or qty <= 0
        ):
            book.unbooked += 1
            continue
        signed = qty if side in LONG_SIDES else -qty
        pos = book.positions.setdefault(symbol, Position())
        if pos.qty == 0 or (pos.qty > 0) == (signed > 0):
            total = abs(pos.qty) + qty
            pos.avg = (abs(pos.qty) * pos.avg + qty * price) / total
            pos.qty += signed
            continue
        closed = min(qty, abs(pos.qty))
        direction = 1 if pos.qty > 0 else -1
        book.realized += closed * (price - pos.avg) * direction
        pos.qty += signed
        if pos.qty == 0:
            pos.avg = Decimal(0)
        elif (pos.qty > 0) != (direction > 0):
            pos.avg = price  # flipped: the remainder opened at this fill
    book.realized = book.realized.quantize(TWO)
    return book


def _num(value: Decimal) -> float | int:
    return int(value) if value == value.to_integral_value() else float(value)


def _unbooked_text(book: Book) -> str:
    return f"unknown: {book.unbooked} fill(s) lack side, qty or price"


def _open_count(book: Book) -> int | None:
    """Open symbols in the book; ``None`` when a fill could not be booked."""
    if book.unbooked:
        return None
    return sum(1 for p in book.positions.values() if p.qty != 0)


def _now() -> datetime:
    """Wall clock (UTC); a seam so tests can pin it."""
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

POSITION_KEYS = ("symbol", "side", "qty", "entry", "stop", "target", "bracket")


def _position_marker(text: str) -> list[dict[str, Any]]:
    """One marker row (loud-empty rule; never an invented 0)."""
    row: dict[str, Any] = dict.fromkeys(POSITION_KEYS)
    row["bracket"] = text
    return [row]


@app.get("/tt/intraday/positions")
@widget("table")
def id_positions(request: Request, as_of: str = "") -> list[dict[str, Any]]:
    """Open paper positions of the intraday session (``id_positions``)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return _position_marker("unavailable: " + BLOCKED_REASON)
    session, reason = load_session(_as_of(as_of))
    if session is None:
        mark(DataState.UNAVAILABLE, reason, source=SOURCE)
        return _position_marker("unavailable: " + reason)
    _mark(session)
    book = fold_fills(session.of("fill"))
    rows = [
        {
            "symbol": symbol,
            "side": "LONG" if pos.qty > 0 else "SHORT",
            "qty": _num(abs(pos.qty)),
            "entry": _num(pos.avg.quantize(Decimal("0.0001"))),
            "stop": None,
            "target": None,
            "bracket": BRACKET_UNKNOWN,
        }
        for symbol, pos in sorted(book.positions.items())
        if pos.qty != 0
    ]
    logger.info("intraday: positions=%d unbooked=%d", len(rows), book.unbooked)
    if rows:
        return rows
    if book.unbooked:
        return _position_marker(_unbooked_text(book))
    state = "ended" if session.ended else "in progress"
    return _position_marker(f"flat: no open paper positions (session {state})")


def _condition(spec: dict[str, Any]) -> str:
    kind = spec.get("kind")
    if kind == "price_threshold":
        return f"crosses {spec.get('crosses')} {spec.get('price')}"
    if kind == "percent_change":
        return f"|change| ≥ {spec.get('threshold_pct')}% ({spec.get('window')})"
    if kind == "volume_spike":
        return (
            f"volume ≥ {spec.get('ratio_vs_avg')}× "
            f"avg {spec.get('avg_window', 20)} bars"
        )
    return "unknown condition"


ALERT_KEYS = ("alert", "symbol", "condition", "state", "fired", "fired_count")


def _alert_marker(state: str) -> list[dict[str, Any]]:
    row: dict[str, Any] = dict.fromkeys(ALERT_KEYS)
    row["state"] = state
    return [row]


def _load_alerts() -> tuple[list[dict[str, Any]] | None, str]:
    """Return the validated alert store entries; ``(None, reason)`` if unreadable."""
    # pylint: disable=import-outside-toplevel
    try:
        from openbb_fmp_trading.models.alert import Alert
    except ImportError:
        return None, NOT_INSTALLED
    path = alerts_path()
    if not path.is_file():
        return [], ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("not a list")
        alerts = [Alert.model_validate(item).model_dump(mode="json") for item in data]
    except (OSError, ValueError) as exc:  # pydantic errors are ValueErrors
        logger.warning("intraday: alert store unreadable (%s)", type(exc).__name__)
        return None, "the alert store is unreadable"
    return alerts, ""


@app.get("/tt/intraday/alerts")
@widget("table")
def id_alerts_mgr(request: Request, as_of: str = "") -> list[dict[str, Any]]:
    """Intraday alerts and their session firings (``id_alerts_mgr``)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return _alert_marker("unavailable")
    alerts, reason = _load_alerts()
    if alerts is None:
        mark(DataState.UNAVAILABLE, reason, source=SOURCE)
        return _alert_marker("unavailable")
    session, _ = load_session(_as_of(as_of))
    fired: dict[str, str] = {}
    if session is not None:
        for event in session.events:
            if event.event_type == "alert":
                fired[str((event.payload or {}).get("alert_id"))] = event.ts.isoformat()
        _mark(session)
    else:
        mark(DataState.PARTIAL, "alert store only; no session journal", source=SOURCE)
    rows = []
    for alert in alerts:
        spec = alert.get("spec") or {}
        aid = str(alert.get("id"))
        when = fired.pop(aid, None)
        state = "fired" if when else ("armed" if alert.get("is_active") else "inactive")
        rows.append(
            {
                "alert": aid,
                "symbol": spec.get("symbol"),
                "condition": _condition(spec),
                "state": state,
                "fired": when,
                "fired_count": alert.get("fired_count"),
            }
        )
    if session is not None:
        for event in session.events:  # firings of alerts since deleted
            payload = event.payload or {}
            aid = str(payload.get("alert_id"))
            if event.event_type == "alert" and aid in fired:
                rows.append(
                    {
                        "alert": aid,
                        "symbol": payload.get("symbol"),
                        "condition": payload.get("condition"),
                        "state": "fired (alert since deleted)",
                        "fired": fired.pop(aid),
                        "fired_count": None,
                    }
                )
    logger.info("intraday: alerts=%d", len(rows))
    return rows or _alert_marker("no alerts configured")


def _risk_config() -> dict[str, Any]:
    # pylint: disable=import-outside-toplevel
    try:
        from openbb_fmp_trading.models import RiskConfig
    except ImportError:
        return {}
    return RiskConfig().model_dump()


@app.get("/tt/intraday/gates")
@widget("table")
def id_risk_gates(request: Request, as_of: str = "") -> list[dict[str, Any]]:
    """Risk gates G1..G8 with the session's vetoes and values (``id_risk_gates``)."""
    config = _risk_config()
    session: Session | None = None
    reason = BLOCKED_REASON
    if authorized(request):
        session, reason = load_session(_as_of(as_of))
    if session is None:
        mark(DataState.UNAVAILABLE, reason, source=SOURCE)
    else:
        _mark(session)
    vetoes: dict[str, list[dict[str, Any]]] = {}
    for veto in session.of("veto") if session else []:
        code = str(veto.get("reason_code") or veto.get("gate") or "unknown")
        vetoes.setdefault(code, []).append(veto)
    known = [g[0] for g in GATES]
    codes = known + sorted(c for c in vetoes if c not in known)
    names = {code: (name, rule) for code, name, rule in GATES}
    rows = []
    for code in codes:
        name, rule = names.get(code, (code, "close reduces only"))
        try:
            rule_text = rule.format(**config) if config else "unknown"
        except (KeyError, IndexError):
            rule_text = "unknown"
        hits = vetoes.get(code, [])
        if session is None:
            count, state, last = None, "unknown", None
        elif hits:
            count, state = len(hits), f"❌ rejected {len(hits)}×"
            last = f"{hits[-1].get('plan_symbol') or '?'}: {hits[-1].get('reason')}"
        else:
            count, state, last = 0, "✅ no veto this session", None
        rows.append(
            {
                "gate": code,
                "name": name,
                "rule": f"{rule_text} (fmp_trading default)",
                "vetoes": count,
                "last_veto": last,
                "state": state,
            }
        )
    logger.info(
        "intraday: gates=%d vetoes=%d", len(rows), sum(map(len, vetoes.values()))
    )
    return rows


@app.get("/tt/intraday/eod")
@widget("markdown")
def id_eod(request: Request, as_of: str = "") -> str:
    """End-of-day summary of the paper session (``id_eod``)."""
    title = "#### EOD report (PAPER ONLY)"
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return f"{title}\n\nBlocked: {BLOCKED_REASON}"
    session, reason = load_session(_as_of(as_of))
    if session is None:
        mark(DataState.UNAVAILABLE, reason, source=SOURCE)
        return f"{title}\n\n**Unavailable:** {reason}."
    _mark(session)
    book = fold_fills(session.of("fill"))
    vetoes: dict[str, int] = {}
    for veto in session.of("veto"):
        code = str(veto.get("reason_code") or veto.get("gate") or "unknown")
        vetoes[code] = vetoes.get(code, 0) + 1
    end = session.of("session_end")
    authoritative = _dec(end[-1].get("realized_pnl")) if end else None
    if authoritative is not None:
        pnl = f"{authoritative:+,.2f} (session end, authoritative)"
    elif book.fills and not book.unbooked:
        pnl = f"{book.realized:+,.2f} (reconstructed from fills, average cost)"
    elif book.fills:
        pnl = f"unknown ({book.unbooked} fill(s) lack side, qty or price)"
    else:
        pnl = "unknown (no fills journaled)"
    commissions = [_dec(f.get("commission")) for f in session.of("fill")]
    known = [c for c in commissions if c is not None]
    comm = f"{sum(known, Decimal(0)):,.2f}" if known else "unknown"
    open_count = _open_count(book)
    status = "ended" if session.ended else "in progress"
    if session.stale:
        status += f"; stale (latest session is {session.day.isoformat()})"
    veto_text = ", ".join(f"{k} ×{v}" for k, v in sorted(vetoes.items())) or "none"
    logger.info("intraday: eod fills=%d vetoes=%d", book.fills, sum(vetoes.values()))
    return (
        f"{title} · {session.day.isoformat()}\n\n"
        f"- Session: `{session.session_id}` ({status})\n"
        f"- Orders: {len(session.of('order'))} · Fills: {book.fills}\n"
        f"- Realized P&L: {pnl}\n"
        f"- Commissions: {comm}\n"
        f"- Open positions: {'unknown' if open_count is None else open_count}\n"
        f"- Gate vetoes: {veto_text}\n"
        f"- Alerts fired: {len(session.of('alert'))}\n\n"
        "_Paper only. Read from the session journal; no orders are placed here._"
    )


# ---------------------------------------------------------------------------
# Sector counts and cooldowns (read-only views of the G4/G5 risk state)
# ---------------------------------------------------------------------------

SECTOR_KEYS = ("sector", "symbol", "open_positions", "cap", "state")
SECTOR_UNKNOWN = "unknown: sectors are not journaled by the session"
G5_REASON_RE = re.compile(r"^sector (?P<sector>.+) at cap (?P<n>\d+)/(?P<cap>\d+)")
COOLDOWN_KEYS = ("rule", "scope", "state", "until")
STOP_INTENT = "exit_stop"


def _cap(config: dict[str, Any], key: str) -> Any:
    return config.get(key) if config else None


@app.get("/tt/intraday/sectors")
@widget("table")
def id_sector_counts(request: Request, as_of: str = "") -> list[dict[str, Any]]:
    """Open positions per sector against the G5 cap (``id_sector_counts``).

    The session journals no sector, so each open symbol shows its sector as
    unknown with that reason. A G5 veto carries the sector and its count at
    the cap, so those rows are exact.
    """
    marker: dict[str, Any] = dict.fromkeys(SECTOR_KEYS)
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return [{**marker, "state": "unavailable: " + BLOCKED_REASON}]
    session, reason = load_session(_as_of(as_of))
    if session is None:
        mark(DataState.UNAVAILABLE, reason, source=SOURCE)
        return [{**marker, "state": "unavailable: " + reason}]
    _mark(session)
    cap = _cap(_risk_config(), "max_positions_per_sector")
    book = fold_fills(session.of("fill"))
    rows: list[dict[str, Any]] = [
        {
            "sector": None,
            "symbol": symbol,
            "open_positions": 1,
            "cap": cap,
            "state": SECTOR_UNKNOWN,
        }
        for symbol, pos in sorted(book.positions.items())
        if pos.qty != 0
    ]
    g5: dict[str, dict[str, Any]] = {}
    for veto in session.of("veto"):
        match = G5_REASON_RE.match(str(veto.get("reason") or ""))
        if veto.get("reason_code") != "G5" or not match:
            continue
        g5[match["sector"]] = {
            "sector": match["sector"],
            "symbol": veto.get("plan_symbol"),
            "open_positions": int(match["n"]),
            "cap": int(match["cap"]),
            "state": f"❌ G5 vetoed {veto.get('plan_symbol') or '?'} at the cap",
        }
    rows.extend(g5[s] for s in sorted(g5))
    logger.info(
        "intraday: sector rows=%d g5=%d unbooked=%d", len(rows), len(g5), book.unbooked
    )
    if book.unbooked:
        rows.append({**marker, "cap": cap, "state": _unbooked_text(book)})
    if rows:
        return rows
    return [{**marker, "open_positions": 0, "cap": cap, "state": "flat"}]


def _stopouts(session: Session, minutes: int) -> dict[str, datetime]:
    """Cooldown expiry per symbol: each filled ``exit_stop`` order + ``minutes``.

    Mirrors ``IntradaySession._start_stopout_cooldown``: the expiry is the
    fill's journal time plus ``cooldown_after_stopout_min``.
    """
    stop_refs: set[str] = set()
    until: dict[str, datetime] = {}
    for event in session.events:
        payload = event.payload or {}
        ref = payload.get("order_ref")
        if event.event_type == "order" and payload.get("intent") == STOP_INTENT:
            stop_refs.add(str(ref))
        elif event.event_type == "fill" and str(ref) in stop_refs:
            symbol = payload.get("symbol")
            if isinstance(symbol, str):
                until[symbol] = event.ts + timedelta(minutes=minutes)
    return until


@app.get("/tt/intraday/cooldowns")
@widget("table")
def ti_risk_cooldowns(request: Request, as_of: str = "") -> list[dict[str, Any]]:
    """G4 stop-out cooldowns and the session caps in force (``ti_risk_cooldowns``)."""
    marker: dict[str, Any] = dict.fromkeys(COOLDOWN_KEYS)
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return [{**marker, "state": "unavailable: " + BLOCKED_REASON}]
    session, reason = load_session(_as_of(as_of))
    if session is None:
        mark(DataState.UNAVAILABLE, reason, source=SOURCE)
        return [{**marker, "state": "unavailable: " + reason}]
    _mark(session)
    config = _risk_config()
    minutes = _cap(config, "cooldown_after_stopout_min")
    rows: list[dict[str, Any]] = []
    if minutes is None:
        rows.append(
            {
                **marker,
                "rule": "Cooldown after stop",
                "state": "unknown: " + NOT_INSTALLED,
            }
        )
    else:
        now = _now()
        for symbol, until in sorted(_stopouts(session, int(minutes)).items()):
            rows.append(
                {
                    "rule": "Cooldown after stop",
                    "scope": symbol,
                    "state": "active" if until > now else "expired",
                    "until": until.isoformat(),
                }
            )
        if not rows:
            rows.append(
                {
                    "rule": "Cooldown after stop",
                    "scope": "session",
                    "state": "none: no stop-out fills journaled",
                    "until": None,
                }
            )
    book = fold_fills(session.of("fill"))
    open_count = _open_count(book)
    max_open = _cap(config, "max_open_positions")
    rows.append(
        {
            "rule": "Max open positions",
            "scope": "session",
            "state": (
                _unbooked_text(book)
                if open_count is None
                else f"{open_count} / {max_open if max_open is not None else 'unknown'}"
            ),
            "until": None,
        }
    )
    rows.append(
        {
            "rule": "Daily loss cap",
            "scope": "session",
            "state": (
                "unknown: equity marks are not journaled "
                f"(cap {_cap(config, 'day_dd_pct')}%)"
            ),
            "until": None,
        }
    )
    rows.append(
        {
            "rule": "Sector cap",
            "scope": "per sector",
            "state": (
                f"{SECTOR_UNKNOWN} "
                f"(cap {_cap(config, 'max_positions_per_sector')} per sector)"
            ),
            "until": None,
        }
    )
    logger.info("intraday: cooldown rows=%d", len(rows))
    return rows
