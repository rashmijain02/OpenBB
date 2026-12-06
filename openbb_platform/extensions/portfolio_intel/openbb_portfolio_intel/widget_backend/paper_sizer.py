"""Paper position sizer and paper order batches (#1510, AC-19).

Two read-only, token-gated widget routes for the Advisor's Trading
Intelligence app. Paper only: neither route places, prepares or approves an
order, and there is no submit route here.

* ``GET /tt/sizer`` (``ti_plan_sizer``): risk-percent sizing of one plan on
  the paper account, ``shares = floor(equity * risk% / |entry - stop|)``,
  and the fmp_trading ``RiskManager`` gates G1..G8 run on the sized plan
  (:meth:`RiskManager.gate_report`, every gate, no short-circuit). Owner
  decision on #1466: the G6 cap (10% of equity) is kept and never clamped. A
  plan G6 rejects is shown, flagged with the gate's reason and the largest
  size the cap allows, and is never submittable.
* ``GET /tt/batches`` (``tt_batches``): the paper batches in the story
  paper store (``story_paper_requests``, action ``submit_batch``) with their
  gates and approval state. Batches are created and approved only through the
  existing gated flow (``story_paper_prepare``, a person's out-of-band HMAC
  approval, then one ``story_paper_apply``). That flow refuses a batch whose
  gates did not all pass, keys each request by ``operation_id`` (a re-sent
  prepare returns the same request) and applies it once.

Inputs:

* **Equity** is the paper account's cash plus its positions at cost, read
  from TechTrade's paper engine (the account ``/tt/execute/paper-status``
  shows), or an explicit ``equity=``. The engine's positions also feed G2, G7
  and G8; without them those gates are ``unknown``, never a pass.
* **Plan** (entry, stop) is explicit (``entry=`` and ``stop=``) or the
  persisted ``techtrade.plan`` snapshot row for the symbol. Fresh scan plans
  per symbol need the scan snapshot layer (#209), which is not built yet.
* **Risk %** is ``risk_pct=`` or the owner default ``PI_SIZER_RISK_PCT``,
  else fmp_trading's ``RiskConfig.risk_per_trade`` (1%).

G3 (day drawdown) and G4 (cooldown) are intraday-session gates: they are
shown as ``session`` and re-run by the session, not evaluated here. Unknown,
unavailable and zero stay distinct; nothing is invented. Logs carry counts
and codes only, never values.
"""

from __future__ import annotations

import hmac
import importlib.util
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from openbb_portfolio_intel.widget_backend import (
    _shared,
    provenance as pv,
)
from openbb_portfolio_intel.widget_backend._app import app
from openbb_portfolio_intel.widget_backend.provenance import DataState, mark, widget

logger = logging.getLogger(__name__)

SOURCE = "paper-sizer"
FORBIDDEN_DETAIL = "paper sizing requires an authorized connection"
BLOCKED_REASON = "blocked: the server has no token configured"
RISK_PCT_ENV = "PI_SIZER_RISK_PCT"
MAX_RISK_PCT = Decimal("5")
MAX_BATCHES = 50
#: Gates the intraday session owns; the sizer has no session state for them.
SESSION_GATES = frozenset({"G3", "G4"})
#: Gates that need the paper account's open positions.
BOOK_GATES = frozenset({"G2", "G7", "G8"})
GATES_MISSING = "the fmp_trading risk gates are not installed on this server"
NEEDS_209 = (
    "Fresh scan plans per symbol need the scan snapshot layer (#209, not built "
    "yet); pass entry= and stop= to size a plan now."
)


class NotSubmittable(ValueError):
    """The plan failed or could not evaluate a gate; it can never be batched."""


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
# Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Book:
    """The paper account: cash and open positions (symbol -> (qty, avg cost))."""

    cash: Decimal
    positions: dict[str, tuple[Decimal, Decimal]] = field(default_factory=dict)

    @property
    def at_cost(self) -> Decimal:
        """Open positions' notional at average cost."""
        return sum((abs(q) * c for q, c in self.positions.values()), Decimal(0))

    @property
    def equity(self) -> Decimal:
        """Cash plus positions at cost (no marks are read here)."""
        return self.cash + self.at_cost


def paper_book() -> tuple[Book | None, str]:
    """Read the paper engine's account and positions; ``(None, reason)`` if not.

    Same engine and configuration as ``/tt/execute/paper-status``. Read only:
    the engine is opened with ``initialize=False`` and closed again.
    """
    if pv.demo_mode() == "only":
        return None, "PI_DEMO_MODE=only: the paper account is not read"
    # pylint: disable=import-outside-toplevel
    try:
        from openbb_techtrade.execution.paper_engine import get_default_engine
    except ImportError:
        return None, "the TechTrade paper engine is not installed"
    db_path = Path(
        os.environ.get(
            "PI_PAPER_DB", str(Path.home() / ".portfolio_intel" / "paper.db")
        )
    )
    if (
        os.environ.get("PI_PAPER_ENGINE", "mysql").strip().lower() == "sqlite"
        and not db_path.exists()
    ):
        return None, "no paper account yet (no paper batches applied)"
    try:
        engine = get_default_engine(
            db_path=db_path, allow_fallback=False, initialize=False
        )
    except Exception as exc:  # noqa: BLE001 - any driver/connect failure
        logger.warning("paper-sizer: paper engine unreachable (%s)", type(exc).__name__)
        return None, "the paper engine is unreachable"
    try:
        if not engine.is_initialized():
            return None, "no paper account yet (no paper batches applied)"
        account = engine.get_account()
        positions = {
            str(p.symbol).upper(): (Decimal(p.quantity), Decimal(p.avg_cost))
            for p in engine.get_positions()
            if Decimal(p.quantity) != 0
        }
        return Book(cash=Decimal(account.cash), positions=positions), ""
    except Exception as exc:  # noqa: BLE001 - a read on a dropped connection
        logger.warning(
            "paper-sizer: paper account read failed (%s)", type(exc).__name__
        )
        return None, "the paper account could not be read"
    finally:
        try:
            engine.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001  # nosec B110 - closing a broken engine
            logger.debug("paper-sizer: engine close failed")


def persisted_plan(symbol: str) -> tuple[Decimal | None, Decimal | None, str]:
    """Entry and stop of the symbol's persisted ``techtrade.plan`` row."""
    # pylint: disable=import-outside-toplevel,protected-access
    from openbb_portfolio_intel.widget_backend import widgets_endpoints as we

    try:
        rows, _ = we._read_snapshot_rows("techtrade.plan", symbol=symbol)
    except Exception as exc:  # noqa: BLE001 - snapshot store down
        logger.warning("paper-sizer: plan snapshot unreadable (%s)", type(exc).__name__)
        return None, None, "the plan snapshot store is unavailable"
    for row in rows:
        if row.get("excluded"):
            return None, None, str(row.get("note") or "symbol excluded")
        rec = row.get("recommendation")
        values = rec if isinstance(rec, dict) else row
        entry = _decimal(values.get("entry_price"))
        stop = _decimal(values.get("stop_price"))
        if entry is not None and stop is not None:
            return entry, stop, ""
    return None, None, f"no persisted plan for {symbol}. {NEEDS_209}"


def default_risk_pct() -> Decimal:
    """Owner default risk % per trade, else ``RiskConfig.risk_per_trade``."""
    raw = os.environ.get(RISK_PCT_ENV, "").strip()
    if raw:
        value = _decimal(raw)
        if value is not None and Decimal(0) < value <= MAX_RISK_PCT:
            return value
        logger.warning("paper-sizer: %s ignored (out of range)", RISK_PCT_ENV)
    return Decimal(str(_risk_config().risk_per_trade)) * 100


def _risk_config() -> Any:
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_trading.models import RiskConfig

    return RiskConfig()


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


# ---------------------------------------------------------------------------
# Sizing and gates
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Gate:
    """One gate's result: ``pass``, ``REJECT``, ``unknown`` or ``session``."""

    code: str
    gate: str
    status: str
    reason: str = ""


@dataclass(frozen=True)
class Sizing:  # pylint: disable=too-many-instance-attributes
    """A sized paper plan with its gate results."""

    symbol: str
    risk_pct: Decimal
    equity: Decimal | None
    equity_source: str
    entry: Decimal | None
    stop: Decimal | None
    plan_source: str
    shares: int | None = None
    notional: Decimal | None = None
    cap_pct: Decimal | None = None
    cap_notional: Decimal | None = None
    cap_shares: int | None = None
    binding: str = ""
    gates: tuple[Gate, ...] = ()
    reason: str = ""

    @property
    def rejected_by(self) -> tuple[Gate, ...]:
        """The gates that rejected the plan."""
        return tuple(g for g in self.gates if g.status == "REJECT")

    @property
    def submittable(self) -> bool:
        """Sized, no gate rejects and no gate is unknown (#1466)."""
        return (
            self.shares is not None
            and self.shares > 0
            and bool(self.gates)
            and all(g.status in {"pass", "session"} for g in self.gates)
        )


def size_plan(  # pylint: disable=too-many-arguments,too-many-locals
    symbol: str,
    *,
    risk_pct: Decimal,
    equity: Decimal | None,
    equity_source: str,
    entry: Decimal | None,
    stop: Decimal | None,
    plan_source: str,
    book: Book | None = None,
    now: datetime | None = None,
) -> Sizing:
    """Size one plan at ``risk_pct`` of ``equity`` and run gates G1..G8."""
    base = Sizing(
        symbol=symbol,
        risk_pct=risk_pct,
        equity=equity,
        equity_source=equity_source,
        entry=entry,
        stop=stop,
        plan_source=plan_source,
    )
    if equity is None or equity <= 0:
        return _replace(base, reason=f"paper equity unknown: {equity_source}")
    if entry is None or stop is None:
        return _replace(base, reason=f"plan unknown: {plan_source}")
    per_share = abs(entry - stop)
    if entry <= 0 or stop <= 0 or per_share == 0:
        return _replace(base, reason="plan invalid: entry and stop must differ")
    budget = equity * risk_pct / 100
    shares = int((budget / per_share).to_integral_value(rounding=ROUND_FLOOR))
    notional = entry * shares
    config = _risk_config()
    cap_pct = Decimal(str(config.max_position_size_pct_equity))
    cap_notional = equity * cap_pct / 100
    cap_shares = int((cap_notional / entry).to_integral_value(rounding=ROUND_FLOOR))
    gates = _gates(symbol, notional, equity, config, book, now)
    binding = "G6 cap" if notional > cap_notional else "risk %"
    return _replace(
        base,
        shares=shares,
        notional=notional,
        cap_pct=cap_pct,
        cap_notional=cap_notional,
        cap_shares=cap_shares,
        binding=binding,
        gates=gates,
        reason="" if shares > 0 else "risk budget is below one share",
    )


def _replace(sizing: Sizing, **changes: Any) -> Sizing:
    # pylint: disable=import-outside-toplevel
    from dataclasses import replace

    return replace(sizing, **changes)


def _gates(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    symbol: str,
    notional: Decimal,
    equity: Decimal,
    config: Any,
    book: Book | None,
    now: datetime | None,
) -> tuple[Gate, ...]:
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_trading.core.risk_manager import RiskManager
    from openbb_fmp_trading.models import TickData

    manager = RiskManager(config=config, starting_equity=equity)
    if book is not None:
        manager.open_positions_by_symbol = {
            s: q for s, (q, _) in book.positions.items()
        }
        manager.total_notional = book.at_cost
        manager.state.open_position_count = len(book.positions)
    plan = {"symbol": symbol, "notional": notional, "sector": None}
    tick = TickData(ts=now or datetime.now(timezone.utc))
    out = []
    for result in manager.gate_report(plan, tick):
        if result.code in SESSION_GATES:
            out.append(
                Gate(
                    result.code,
                    result.gate,
                    "session",
                    "re-run by the intraday session",
                )
            )
        elif result.code in BOOK_GATES and book is None:
            out.append(
                Gate(result.code, result.gate, "unknown", "paper positions unknown")
            )
        elif result.code == "G5" and result.passed:
            out.append(
                Gate("G5", result.gate, "pass", "no sector on the plan; skipped")
            )
        else:
            out.append(
                Gate(
                    result.code,
                    result.gate,
                    "pass" if result.passed else "REJECT",
                    result.reason,
                )
            )
    return tuple(out)


def batch_arguments(sizing: Sizing, plan_id: str) -> dict[str, Any]:
    """Arguments for the gated ``submit_batch`` prepare; refuses a failed plan.

    Only a plan whose gates all pass can become a batch (#1466). The session
    gates (G3, G4) are re-run by the session and are not claimed here.
    """
    if not sizing.submittable:
        failed = ", ".join(
            g.code for g in sizing.gates if g.status not in {"pass", "session"}
        )
        raise NotSubmittable(
            "this plan can never be submitted"
            + (f" (gates: {failed})" if failed else f" ({sizing.reason})")
        )
    side = "Buy" if (sizing.entry or 0) > (sizing.stop or 0) else "SellShort"
    return {
        "plan_id": plan_id,
        "tickets": [
            {"symbol": sizing.symbol, "action": side, "quantity": str(sizing.shares)}
        ],
        "verdict_gate_pass": True,
        "verdict_gates": [
            {"name": g.code, "threshold": g.gate, "actual": g.status, "passed": True}
            for g in sizing.gates
            if g.status == "pass"
        ],
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _money(value: Decimal | None) -> str:
    return "unknown" if value is None else f"{value:,.2f}"


_ICON = {"pass": "✅", "REJECT": "❌", "unknown": "❔", "session": "⏱"}


def render_sizing(s: Sizing) -> str:
    """Markdown for ``ti_plan_sizer``; also the AI sidebar's context."""
    lines = [
        f"### Size **{s.symbol}** (PAPER ONLY)",
        f"- Paper equity: {_money(s.equity)} ({s.equity_source})",
        f"- Risk per trade: **{s.risk_pct}%**"
        + (f" = {_money(s.equity * s.risk_pct / 100)}" if s.equity else ""),
        f"- Plan ({s.plan_source}): entry {_money(s.entry)} · stop {_money(s.stop)}",
    ]
    if s.shares is None:
        lines += ["", f"**Size: unknown.** {s.reason}"]
        return "\n".join(lines)
    lines += [
        f"- **Size: {s.shares} shares** (notional {_money(s.notional)}); "
        f"binding constraint: **{s.binding}**",
        f"- G6 cap: {s.cap_pct}% of equity = {_money(s.cap_notional)} "
        f"(at most {s.cap_shares} shares)",
        "",
        "| Gate | Rule | Result | Reason |",
        "|---|---|---|---|",
    ]
    for g in s.gates:
        lines.append(
            f"| {g.code} | {g.gate} | {_ICON.get(g.status, '')} {g.status} "
            f"| {g.reason or '-'} |"
        )
    if s.rejected_by:
        codes = ", ".join(g.code for g in s.rejected_by)
        lines += [
            "",
            f"**REJECTED by {codes}: this plan can never be submitted.** "
            "The G6 cap is kept and the size is not clamped (#1466).",
        ]
    elif s.submittable:
        lines += [
            "",
            "Every evaluated gate passes. A batch is created only through the "
            "gated paper flow (prepare, a person's approval, apply once).",
        ]
    else:
        lines += [
            "",
            f"**Not submittable:** {s.reason or 'a gate could not be evaluated'}.",
        ]
    lines += ["", "_Sizing preview only. Paper only; nothing is routed live._"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Routes (GET only; there is no submit route)
# ---------------------------------------------------------------------------


@app.get("/tt/sizer")
@widget("markdown")
def ti_plan_sizer(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    request: Request,
    symbol: str = "AAPL",
    risk_pct: str = "",
    equity: str = "",
    entry: str = "",
    stop: str = "",
) -> str:
    """Risk-% position sizer with gate results (``ti_plan_sizer``)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return "### Position sizer (PAPER ONLY)\n\nBlocked: " + BLOCKED_REASON
    # pylint: disable=import-outside-toplevel,protected-access
    from openbb_portfolio_intel.widget_backend.widgets_endpoints import (
        _validate_symbol,
    )

    sym = _validate_symbol(symbol)
    if importlib.util.find_spec("openbb_fmp_trading") is None:
        mark(DataState.UNAVAILABLE, GATES_MISSING, source=SOURCE)
        return (
            f"### Size **{sym}** (PAPER ONLY)\n\n" f"**Unavailable:** {GATES_MISSING}."
        )
    pct = _param(risk_pct, "risk_pct") if risk_pct else default_risk_pct()
    if not Decimal(0) < pct <= MAX_RISK_PCT:
        raise HTTPException(status_code=400, detail="risk_pct must be in (0, 5]")
    book, book_reason = paper_book()
    if equity:
        eq: Decimal | None = _param(equity, "equity")
        eq_source = "explicit"
    elif book is not None:
        eq, eq_source = book.equity, "paper account: cash + positions at cost"
    else:
        eq, eq_source = None, book_reason
    if entry or stop:
        en: Decimal | None = _param(entry, "entry")
        st: Decimal | None = _param(stop, "stop")
        plan_source = "explicit"
    else:
        en, st, why = persisted_plan(sym)
        plan_source = "persisted techtrade plan" if en is not None else why
    sizing = size_plan(
        sym,
        risk_pct=pct,
        equity=eq,
        equity_source=eq_source,
        entry=en,
        stop=st,
        plan_source=plan_source,
        book=book,
    )
    if sizing.shares is None:
        mark(DataState.UNAVAILABLE, sizing.reason.split(":")[0], source=SOURCE)
    else:
        mark(DataState.LIVE, "paper sizing", source=SOURCE, as_of=pv.now_iso())
    logger.info(
        "paper-sizer: sized=%s gates=%d rejected=%d",
        sizing.shares is not None,
        len(sizing.gates),
        len(sizing.rejected_by),
    )
    return render_sizing(sizing)


def _param(raw: str, name: str) -> Decimal:
    value = _decimal(raw.strip())
    if value is None or value <= 0:
        raise HTTPException(status_code=400, detail=f"{name} must be a positive number")
    return value


def batch_store_path() -> Path | None:
    """Return the story run store that holds paper requests, if any."""
    # pylint: disable=import-outside-toplevel
    try:
        from openbb_mcp_server.story_adapters.registry import default_store_path
    except ImportError:
        return None
    return default_store_path()


_APPROVAL = {
    "pending": ("awaiting approval", "⏳ awaiting approval"),
    "expired": ("expired", "⌛ expired; prepare again"),
    "applying": ("approved", "⏳ applying"),
    "applied": ("approved", "✅ applied to paper"),
    "failed": ("approved", "⛔ apply failed"),
    "withdrawn": ("withdrawn", "↩ withdrawn"),
    "superseded": ("superseded", "↩ superseded"),
}


def batch_rows(path: Path, now: datetime | None = None) -> list[dict[str, Any]]:
    """Newest paper batches from the store, opened read-only."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='story_paper_requests'"
        ).fetchone()
        if found is None:
            return []
        rows = conn.execute(
            "SELECT request_id, arguments, status, expires_at, created_at"
            " FROM story_paper_requests WHERE action = 'submit_batch'"
            " ORDER BY created_at DESC LIMIT ?",
            (MAX_BATCHES,),
        ).fetchall()
    finally:
        conn.close()
    current = now or datetime.now(timezone.utc)
    out = []
    for row in rows:
        try:
            args = json.loads(row["arguments"])
        except (TypeError, ValueError):
            args = {}
        status = str(row["status"])
        try:
            if (
                status == "pending"
                and datetime.fromisoformat(row["expires_at"]) <= current
            ):
                status = "expired"
        except (TypeError, ValueError):
            pass
        approval, state = _APPROVAL.get(status, (status, status))
        gates = args.get("verdict_gates") or []
        failed = [str(g.get("name")) for g in gates if not g.get("passed")]
        if failed or not args.get("verdict_gate_pass"):
            gate_text = "❌ " + (", ".join(failed) or "verdict failed")
        elif gates:
            gate_text = (
                f"✅ {len(gates)} passed ("
                + ", ".join(str(g.get("name")) for g in gates)
                + ")"
            )
        else:
            gate_text = "✅ verdict passed"
        out.append(
            {
                "batch": str(row["request_id"])[:12],
                "plan": str(args.get("plan_id") or "unknown"),
                "orders": len(args.get("tickets") or []),
                "gates": gate_text,
                "approval": approval,
                "state": state,
                "created": str(row["created_at"]),
            }
        )
    return out


def _batch_status_row(state: str) -> list[dict[str, Any]]:
    """One marker row for an empty batch table (loud-empty rule; no invented 0)."""
    return [
        {
            "batch": None,
            "plan": None,
            "orders": None,
            "gates": None,
            "approval": None,
            "state": state,
            "created": None,
        }
    ]


@app.get("/tt/batches")
@widget("table")
def tt_batches(request: Request) -> list[dict[str, Any]]:
    """Paper order batches, their gates and approval state (``tt_batches``)."""
    if not authorized(request):
        mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)
        return _batch_status_row("unavailable")
    path = batch_store_path()
    if path is None or not path.is_file():
        mark(
            DataState.UNAVAILABLE, "no paper batch store on this server", source=SOURCE
        )
        return _batch_status_row("unavailable")
    try:
        rows = batch_rows(path)
    except sqlite3.Error as exc:
        logger.warning("paper-batches: store unreadable (%s)", type(exc).__name__)
        mark(
            DataState.UNAVAILABLE, "the paper batch store is unreadable", source=SOURCE
        )
        return _batch_status_row("unavailable")
    mark(DataState.LIVE, "paper batch store", source=SOURCE, as_of=pv.now_iso())
    logger.info("paper-batches: rows=%d", len(rows))
    return rows or _batch_status_row("no paper batches yet")
