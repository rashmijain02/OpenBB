"""TechTrade story tools (#2316, N05d).

Routes under ``/api/v1/story/techtrade``, the server-side form of the
calculations the TechTrade notebooks run on top of the engine's outputs:

- ``POST /market_weather``: chapter 1's market traffic light for a symbol
  (SPY by default), optionally combined with a phase-7 score.
- ``POST /institutional``: chapter 1's 13F institutional-ownership summary
  from the server's local SEC 13F index.
- ``POST /actionable_plans``: chapter 2's ranking, actionable filter,
  time-stop dates, vote audit and risk scaling over ``techtrade_scan`` plans.
- ``POST /round_trip_pnl``: chapter 3's realized P&L for simulated fills.
- ``POST /replay``: chapter 6's forward-bar replay and discipline summary.
- ``POST /indicator_config``: chapter 5's default indicator config, the
  tuned-segment summary and a candidate's knob diff.
- ``POST /limit_entry``: chapter 1 section 4.6's patient limit entry: a plan
  built from caller-supplied synthetic levels, its ``entry_mode`` orders and
  paper fills over caller-supplied bars (#1753). It reads no provider, no
  account and no held position.

The math is :mod:`openbb_techtrade.engine.story_analytics`. Provider data
comes through three seams (``_daily_closes``, ``_forward_bars``,
``_institutional``); a provider failure is an error, never a made-up
reading. Inputs are bounded and numbers must be finite.
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import logging
import math
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

import pandas as pd
from fastapi import APIRouter, Depends, FastAPI, HTTPException, status
from openbb_core.app.service.auth_service import AuthService
from openbb_techtrade.engine.indicators import DEFAULT_CONFIG, build_indicator_panel
from openbb_techtrade.engine.plan import build_plans, materialize_orders
from openbb_techtrade.engine.story_analytics import (
    actionable_plans,
    config_diff,
    market_weather,
    replay_recommendation,
    replay_summary,
    round_trip_pnl,
)
from openbb_techtrade.execution.broker import PaperBroker, simulate
from openbb_techtrade.models import EntryExitRule, MoverSignal
from openbb_techtrade.tuning.tuned_defaults import read_tuned
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

logger = logging.getLogger(__name__)

MAX_PLANS = 200
MAX_FILLS = 100
MAX_REPLAYS = 25
MAX_SCENARIOS = 10
MAX_SCENARIO_BARS = 250
# The engine's stop rule (build_plans sizes every preset with the default
# EntryExitRule) and its abstract sizing notional (engine.plan).
_STOP_MULT = Decimal(str(EntryExitRule().atr_stop_mult))
_SIZING_NOTIONAL = Decimal("100000")
_SYMBOL = Annotated[
    str, Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9.\-^=]+$")
]
_TEXT = Annotated[str, Field(max_length=2000)]


def _json_safe(value: Any) -> Any:
    """Replace NaN or infinity with text that is not a number.

    The float check then rejects it with that text as the error's input, so
    the 422 response stays valid JSON.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return f"non-finite number ({value})"
    return value


_FINITE = Annotated[float, BeforeValidator(_json_safe), Field(allow_inf_nan=False)]
_NON_NEGATIVE = Annotated[
    float, BeforeValidator(_json_safe), Field(ge=0, allow_inf_nan=False)
]
_POSITIVE = Annotated[
    float, BeforeValidator(_json_safe), Field(gt=0, allow_inf_nan=False)
]
_PRICE = Annotated[
    Decimal,
    BeforeValidator(_json_safe),
    Field(
        ge=Decimal("0.0001"),
        le=10_000_000,
        max_digits=16,
        decimal_places=6,
        allow_inf_nan=False,
    ),
]


def default_config() -> dict[str, Any]:
    """Return the default indicator configuration as a plain dict."""
    return dataclasses.asdict(DEFAULT_CONFIG)


def _obb() -> Any:
    """Return the in-process Platform app, imported only when a tool runs."""
    from openbb import obb  # pylint: disable=import-outside-toplevel

    return obb


def _daily_closes(symbol: str, lookback_days: int) -> list[float]:
    """Return daily closes for ``symbol`` over ``lookback_days``, oldest first."""
    end = date.today()
    frame = (
        _obb()
        .equity.price.historical(
            symbol=symbol,
            start_date=str(end - timedelta(days=lookback_days)),
            end_date=str(end),
            interval="1d",
            provider="fmp_cached",
        )
        .to_df()
    )
    frame.columns = [str(c).lower() for c in frame.columns]
    if "date" in frame.columns and not isinstance(frame.index, pd.DatetimeIndex):
        frame = frame.set_index(pd.to_datetime(frame["date"]))
    return [float(c) for c in frame.sort_index()["close"].dropna()]


def _forward_bars(symbol: str, as_of: date, days_ahead: int) -> pd.DataFrame:
    """Return the daily bars after ``as_of`` (never at or before it)."""
    start = as_of + timedelta(days=1)
    frame = (
        _obb()
        .equity.price.historical(
            symbol=symbol,
            start_date=str(start),
            end_date=str(start + timedelta(days=days_ahead * 2)),
            provider="fmp_cached",
        )
        .to_df()
    )
    frame.index = pd.to_datetime(frame.index)
    return frame[frame.index.date > as_of]


def _institutional(symbol: str) -> dict[str, Any] | None:
    """Summarize 13F holdings of ``symbol`` from the local SEC 13F index.

    Returns ``None`` when the index has no CUSIP for the symbol.
    """
    # pylint: disable=import-outside-toplevel
    from openbb_sec.utils.thirteen_f_index import (
        holders_for_cusip,
        institutional_holding_summary,
        resolve_cusip,
        shares_outstanding_from_sec,
    )

    cusips = resolve_cusip(symbol)
    if not cusips:
        return None
    holders = holders_for_cusip(cusips)
    period = holders[0]["period"] if holders else None
    shares = shares_outstanding_from_sec(symbol, period)
    source = "SEC EDGAR (dei:EntityCommonStockSharesOutstanding)"
    if not shares:
        profile = _obb().equity.profile(symbol=symbol, provider="fmp_cached").results
        shares = getattr(profile[0], "shares_outstanding", None) if profile else None
        source = "fmp_cached profile" if shares else "unavailable"
    summary = institutional_holding_summary(
        cusips, period=period, shares_outstanding=shares
    )
    return {
        **summary,
        "shares_outstanding_source": source,
        "top_holders": [
            {
                "filer_name": h.get("filer_name"),
                "shares": h.get("shares"),
                "value_usd": h.get("value_usd"),
            }
            for h in holders[:10]
        ],
    }


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MarketWeatherRequest(_Strict):
    """A symbol to read and an optional phase-7 composite score."""

    symbol: _SYMBOL = "SPY"
    lookback_days: Annotated[int, Field(ge=300, le=1000)] = 365
    p7_composite_score: (
        Annotated[
            float, BeforeValidator(_json_safe), Field(ge=0, le=5, allow_inf_nan=False)
        ]
        | None
    ) = None


class SymbolRequest(_Strict):
    """One symbol."""

    symbol: _SYMBOL


class Vote(_Strict):
    """One indicator family's vote on a plan."""

    family: Annotated[str, Field(max_length=50)]
    name: Annotated[str, Field(max_length=50)]
    vote: _FINITE
    weight: _FINITE


class Plan(_Strict):
    """The fields of a ``techtrade_scan`` / ``techtrade_plan`` plan this uses."""

    symbol: _SYMBOL
    segment: Annotated[str, Field(max_length=100)] = ""
    score: _FINITE
    action: Annotated[str, Field(max_length=20)] = ""
    conviction: Annotated[str, Field(max_length=20)] = ""
    risk_reward: _NON_NEGATIVE = 0.0
    position_size: _NON_NEGATIVE = 0.0
    entry_price: _NON_NEGATIVE | None = None
    stop_price: _NON_NEGATIVE | None = None
    target_price: _NON_NEGATIVE | None = None
    time_stop_bars: Annotated[int, Field(ge=0, le=10_000)] | None = None
    as_of: date | None = None
    votes: list[Vote] = Field(default_factory=list, max_length=50)
    reasoning: _TEXT | None = None
    caveats: _TEXT | None = None


class ActionablePlansRequest(_Strict):
    """Plans and the review's filters."""

    plans: list[Plan] = Field(max_length=MAX_PLANS)
    conviction: Annotated[str, Field(max_length=20)] = "High"
    min_risk_reward: _NON_NEGATIVE = 2.0
    per_sector_cap: Annotated[int, Field(ge=1, le=50)] = 2
    base_risk: Annotated[
        float, BeforeValidator(_json_safe), Field(gt=0, le=1, allow_inf_nan=False)
    ] = 0.01
    risk_levels: list[
        Annotated[
            float, BeforeValidator(_json_safe), Field(gt=0, le=1, allow_inf_nan=False)
        ]
    ] = Field(default_factory=lambda: [0.005, 0.015, 0.02], max_length=10)


class Fill(_Strict):
    """One simulated fill."""

    side: Literal["buy", "sell", "sell_short", "buy_to_cover"]
    price: _POSITIVE
    quantity: _POSITIVE
    slippage: _NON_NEGATIVE = 0.0
    commission: _NON_NEGATIVE = 0.0
    timestamp: Annotated[str, Field(max_length=40)] | None = None


class RoundTripRequest(_Strict):
    """Fills of one simulated position, in order."""

    fills: list[Fill] = Field(max_length=MAX_FILLS)


class Recommendation(_Strict):
    """One recommendation to replay."""

    symbol: _SYMBOL
    action: Literal["BUY", "SELL_SHORT"]
    entry_price: _POSITIVE
    stop_price: _POSITIVE
    target_price: _POSITIVE
    position_size: _POSITIVE
    conviction: Annotated[str, Field(max_length=20)] = ""
    risk_reward: _NON_NEGATIVE | None = None


class ReplayRequest(_Strict):
    """Recommendations made on ``as_of`` and how far forward to look."""

    recommendations: list[Recommendation] = Field(min_length=1, max_length=MAX_REPLAYS)
    as_of: date
    days_ahead: Annotated[int, Field(ge=1, le=60)] = 30


def run_replay(request: ReplayRequest) -> dict[str, Any]:
    """Replay each recommendation; a failed fetch is that outcome, not an error."""
    outcomes = []
    for rec in request.recommendations:
        fields = rec.model_dump()
        try:
            bars = _forward_bars(rec.symbol.upper(), request.as_of, request.days_ahead)
            outcome = replay_recommendation(fields, bars)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("story replay fetch failed for %s: %s", rec.symbol, exc)
            outcome = {"status": "fetch-failed"}
        outcome.update(
            {
                "symbol": rec.symbol.upper(),
                "as_of": request.as_of.isoformat(),
                "action": rec.action,
                "conviction": rec.conviction,
                "r:r": rec.risk_reward,
            }
        )
        outcomes.append(outcome)
    return {"outcomes": outcomes, "summary": replay_summary(outcomes)}


class Bar(_Strict):
    """One synthetic daily bar after the plan date."""

    session: date
    open: _PRICE
    high: _PRICE
    low: _PRICE
    close: _PRICE

    @model_validator(mode="after")
    def _consistent(self) -> Bar:
        if (
            not self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
        ):
            raise ValueError("a bar needs low <= open, close <= high")
        return self


class Scenario(_Strict):
    """A named forward-bar path to paper-fill the orders over."""

    name: Annotated[str, Field(min_length=1, max_length=100)]
    bars: list[Bar] = Field(min_length=1, max_length=MAX_SCENARIO_BARS)


class LimitEntryRequest(_Strict):
    """Synthetic levels for one plan, and the bar paths to fill it over.

    Nothing here is read from a provider or an account: the caller supplies
    the signal, the levels and the bars, as notebook section 4.6 does.
    """

    symbol: _SYMBOL = "DEMO"
    segment: Annotated[str, Field(max_length=100)] = "Synthetic"
    as_of: date
    preset: Literal["trend_follow", "mean_revert", "breakout"] = "trend_follow"
    risk: Annotated[
        float, BeforeValidator(_json_safe), Field(gt=0, le=0.1, allow_inf_nan=False)
    ] = 0.01
    score: Annotated[
        float, BeforeValidator(_json_safe), Field(ge=-1, le=1, allow_inf_nan=False)
    ] = 0.72
    direction: Literal["long", "short", "flat"] = "long"
    entry_price: _PRICE
    atr: _PRICE
    ema_fast: _PRICE | None = None
    entry_mode: Literal["market", "limit"] = "limit"
    slippage_bps: Annotated[
        Decimal,
        BeforeValidator(_json_safe),
        Field(ge=0, le=1000, max_digits=10, decimal_places=4, allow_inf_nan=False),
    ] = Decimal("5")
    commission_per_share: Annotated[
        Decimal,
        BeforeValidator(_json_safe),
        Field(ge=0, le=100, max_digits=10, decimal_places=6, allow_inf_nan=False),
    ] = Decimal("0")
    scenarios: list[Scenario] = Field(default_factory=list, max_length=MAX_SCENARIOS)

    @model_validator(mode="after")
    def _sane_levels(self) -> LimitEntryRequest:
        """Reject levels whose stop is not a price or whose size breaks the notional.

        The stop sits ``atr_stop_mult`` ATRs from the entry (the engine's rule)
        and sizing risks ``risk`` of the abstract sizing notional per stop
        distance, so the market position's notional is
        ``entry * risk / (atr_stop_mult * atr)`` of that notional.
        """
        distance = _STOP_MULT * self.atr
        if self.direction == "long" and self.entry_price - distance <= 0:
            raise ValueError("the stop (entry - ATR multiple) must be a positive price")
        if self.entry_price * Decimal(str(self.risk)) > distance:
            raise ValueError("the position notional exceeds the sizing notional")
        return self

    @model_validator(mode="after")
    def _forward_only(self) -> LimitEntryRequest:
        for scenario in self.scenarios:
            sessions = [candle.session for candle in scenario.bars]
            if sessions[0] <= self.as_of:
                raise ValueError(
                    f"scenario {scenario.name!r} starts on or before as_of"
                    " (look-ahead)"
                )
            if any(b <= a for a, b in zip(sessions, sessions[1:])):
                raise ValueError(
                    f"scenario {scenario.name!r} sessions must strictly increase"
                )
        return self


def _unprocessable(code: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": code})


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def run_limit_entry(request: LimitEntryRequest) -> dict[str, Any]:
    """Build the plan, its orders and each scenario's paper fills offline.

    An engine error is a generic 422: no message or value is echoed.
    """
    try:
        result = _limit_entry(request)
    except (ValueError, ArithmeticError) as exc:
        logger.warning("story limit entry rejected: %s", type(exc).__name__)
        raise _unprocessable("limit_entry_unprocessable") from exc
    if any(
        order["intent"] in ("entry", "entry_limit")
        and Decimal(order["quantity"])
        * Decimal(order["limit_price"] or request.entry_price)
        > _SIZING_NOTIONAL
        for order in result["orders"]
    ):
        raise _unprocessable("position_notional_exceeds_sizing_notional")
    return result


def _limit_entry(request: LimitEntryRequest) -> dict[str, Any]:
    symbol = request.symbol.upper()
    signal = MoverSignal(
        symbol=symbol,
        segment=request.segment,
        as_of=request.as_of,
        score=request.score,
        direction=request.direction,
        votes=[],
        rank_in_segment=1,
    )
    levels = (
        request.entry_price,
        float(request.atr),
        None if request.ema_fast is None else float(request.ema_fast),
    )
    plan = build_plans(
        symbols=[symbol],
        preset=request.preset,
        risk=request.risk,
        as_of=request.as_of,
        signal_fetcher=lambda *_args, **_kwargs: [signal],
        level_fetcher=lambda _symbol, *, as_of: levels,
    )[0]
    rec = plan.recommendation
    orders = materialize_orders(plan, entry_mode=request.entry_mode)
    broker = PaperBroker(
        commission_per_share=request.commission_per_share,
        slippage_bps=request.slippage_bps,
    )
    scenarios = []
    for scenario in request.scenarios:
        bars = [
            {**candle.model_dump(exclude={"session"}), "date": candle.session}
            for candle in scenario.bars
        ]
        cancellations: list[dict] = []
        fills = simulate(orders, bars, broker=broker, cancellations=cancellations)
        outcome = "filled" if fills else "expired" if cancellations else "no-fill"
        scenarios.append(
            {
                "name": scenario.name,
                "bars": len(bars),
                "outcome": outcome,
                "fills": [
                    {
                        "order_ref": fill.order_ref,
                        "side": fill.side,
                        "quantity": str(fill.quantity),
                        "price": str(fill.price),
                        "slippage": str(fill.slippage),
                        "commission": str(fill.commission),
                        "timestamp": fill.timestamp.isoformat(),
                    }
                    for fill in fills
                ],
                "cancellations": [
                    {
                        "order_ref": str(item["order_ref"]),
                        "reason": str(item["reason"]),
                        "bars": int(item["bars"]),
                    }
                    for item in cancellations
                ],
            }
        )
    plan_view = {
        "action": rec.action if rec else None,
        "conviction": rec.conviction if rec else None,
        "entry_price": _text(rec.entry_price if rec else None),
        "stop_price": _text(rec.stop_price if rec else None),
        "target_price": _text(rec.target_price if rec else None),
        "position_size": _text(rec.position_size if rec else None),
        "risk_reward": rec.risk_reward if rec else None,
        "time_stop_bars": rec.time_stop_bars if rec else None,
        "limit_available": bool(rec and rec.entry_limit_price is not None),
        "entry_limit_price": _text(rec.entry_limit_price if rec else None),
        "entry_limit_expiry_bars": rec.entry_limit_expiry_bars if rec else None,
        "limit_position_size": _text(rec.limit_position_size if rec else None),
        "limit_risk_reward": rec.limit_risk_reward if rec else None,
    }
    return {
        "synthetic": True,
        "symbol": symbol,
        "as_of": request.as_of.isoformat(),
        "preset": request.preset,
        "entry_mode": request.entry_mode,
        "plan": plan_view,
        "orders": [
            {
                "intent": order.intent,
                "side": order.side,
                "quantity": str(order.quantity),
                "order_type": order.order_type,
                "limit_price": _text(order.limit_price),
                "stop_price": _text(order.stop_price),
                "tif": order.tif,
                "expiry_bars": order.expiry_bars,
            }
            for order in orders
        ],
        "workbook_limit_columns": {
            "Limit Entry": plan_view["entry_limit_price"],
            "Limit Shares": plan_view["limit_position_size"],
            "Limit R:R": plan_view["limit_risk_reward"],
        },
        "scenarios": scenarios,
    }


def tunable_knobs() -> list[dict[str, Any]]:
    """Return the period knobs tuning searches over, with their ranges."""
    # The knob table is pure data; reading it does not import tuneta.
    from openbb_techtrade.tuning.tuneta_adapter import (  # pylint: disable=import-outside-toplevel
        KNOB_TABLE,
    )

    return [
        {"field": field, "indicator": indicator, "low": low, "high": high}
        for field, indicator, (low, high) in KNOB_TABLE
    ]


def _known_knobs(candidate: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(candidate) - set(default_config()))
    if unknown:
        raise ValueError(f"unknown config knobs: {', '.join(unknown)}")
    return candidate


class IndicatorConfigRequest(_Strict):
    """An optional candidate configuration to compare with the defaults."""

    candidate: Annotated[
        dict[Annotated[str, Field(max_length=100)], _FINITE],
        AfterValidator(_known_knobs),
    ] = Field(default_factory=dict, max_length=100)


def _bad_gateway(what: str, exc: Exception) -> HTTPException:
    logger.warning("story techtrade %s failed: %s", what, exc)
    return HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        f"{what} is unavailable from the provider ({type(exc).__name__}).",
    )


def _reading(component: Any) -> dict[str, Any]:
    return {"tone": component.tone, "value": component.value, "label": component.label}


def build_router() -> APIRouter:  # noqa: PLR0915
    """Return the TechTrade story routes."""
    router = APIRouter(prefix="/api/v1/story/techtrade", tags=["story"])
    authenticated = [Depends(AuthService().auth_hook)]

    def _route(path: str, name: str):
        return router.post(
            path,
            operation_id=name,
            dependencies=authenticated,
            openapi_extra={"mcp_config": {"name": name}},
        )

    @_route("/market_weather", "story_market_weather")
    def story_market_weather(request: MarketWeatherRequest) -> dict[str, Any]:
        """Market traffic light: volatility, trend, momentum and the 50/200 cross.

        Green, yellow or red overall; with ``p7_composite_score`` it also says
        trade, watch or pass. Uses daily ``fmp_cached`` closes.
        """
        symbol = request.symbol.upper()
        try:
            closes = _daily_closes(symbol, request.lookback_days)
        except Exception as exc:  # pylint: disable=broad-except
            raise _bad_gateway(f"Daily history for {symbol}", exc) from exc
        try:
            weather = market_weather(
                closes, p7_composite_score=request.p7_composite_score
            )
        except ValueError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
        return {
            "symbol": symbol,
            "closes": len(closes),
            "components": {
                "volatility": _reading(weather.volatility),
                "trend": _reading(weather.trend),
                "momentum": _reading(weather.momentum),
                "cross": _reading(weather.cross),
            },
            "verdict": weather.verdict,
            "action": weather.action,
            "combined": weather.combined,
        }

    @_route("/institutional", "story_institutional_summary")
    def story_institutional_summary(request: SymbolRequest) -> dict[str, Any]:
        """13F institutional ownership of a symbol from the local SEC 13F index.

        Holder count, total shares and value, percent institutional (when
        shares outstanding is known, with its source) and the top holders.
        """
        symbol = request.symbol.upper()
        try:
            summary = _institutional(symbol)
        except Exception as exc:  # pylint: disable=broad-except
            raise _bad_gateway(f"The 13F summary for {symbol}", exc) from exc
        if summary is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"{symbol} has no CUSIP in the local SEC 13F index.",
            )
        return {"symbol": symbol, **summary}

    @_route("/actionable_plans", "story_actionable_plans")
    def story_actionable_plans(request: ActionablePlansRequest) -> dict[str, Any]:
        """Rank scan plans and keep today's actionable ones.

        Actionable: the given conviction, risk/reward of at least
        ``min_risk_reward``, at most ``per_sector_cap`` per segment, strongest
        first, each with its latest exit date. Also explains the top plan's
        votes and scales its quantity to other risk fractions.
        """
        review = actionable_plans(
            [plan.model_dump(mode="json") for plan in request.plans],
            conviction=request.conviction,
            min_risk_reward=request.min_risk_reward,
            per_sector_cap=request.per_sector_cap,
            base_risk=request.base_risk,
            risk_levels=request.risk_levels,
        )
        return dataclasses.asdict(review)

    @_route("/round_trip_pnl", "story_round_trip_pnl")
    def story_round_trip_pnl(request: RoundTripRequest) -> dict[str, Any]:
        """Realized P&L of the first entry and exit among simulated fills.

        Gross, slippage, commission and net; ``status`` is ``open`` or
        ``no-fills`` when no round trip completed.
        """
        return round_trip_pnl([fill.model_dump() for fill in request.fills])

    @_route("/replay", "story_replay_recommendations")
    def story_replay_recommendations(request: ReplayRequest) -> dict[str, Any]:
        """Replay recommendations against the bars that followed ``as_of``.

        Fills at the next open; the first of stop or target touched decides;
        otherwise the position is marked to market. Returns each outcome and
        the win rate, expectancy in R and a breakdown by conviction.
        """
        return run_replay(request)

    @_route("/indicator_config", "story_indicator_config")
    def story_indicator_config(request: IndicatorConfigRequest) -> dict[str, Any]:
        """Return the default indicator config, tuned segments and a candidate's diff.

        Lists each segment tuned on this server with its verdict, the knobs
        tuning searches over with their ranges, and the indicator-panel
        builder's parameters.
        """
        tuned = read_tuned() or {}
        segments = [
            {
                "segment": segment,
                "verdict": (entry.get("meta") or {}).get("verdict"),
                "tuned_at": (entry.get("meta") or {}).get("tuned_at"),
            }
            for segment, entry in sorted((tuned.get("segments") or {}).items())
        ]
        defaults = default_config()
        return {
            "defaults": defaults,
            "tuned_segments": segments,
            "tunable_knobs": tunable_knobs(),
            "diff": (
                config_diff(defaults, request.candidate) if request.candidate else []
            ),
            "panel_parameters": list(
                inspect.signature(build_indicator_panel).parameters
            ),
        }

    @_route("/limit_entry", "story_limit_entry_paper_fills")
    def story_limit_entry_paper_fills(request: LimitEntryRequest) -> dict[str, Any]:
        """Plan a patient limit entry and paper-fill it over synthetic bars.

        Synthetic only: the caller gives the signal score, the entry, ATR and
        EMA-20 levels and the forward bars; nothing is read from a provider,
        an account or a held position. The limit is max(EMA-20, entry - ATR),
        re-sized to the same risk on the abstract 100000 notional. A resting
        limit fills on touch at the limit, on a gap-through at the open, or
        expires after ``entry_limit_expiry_bars`` bars.
        """
        return run_limit_entry(request)

    return router


def compose_techtrade_story_app(source_app: FastAPI) -> FastAPI:
    """Add the TechTrade story routes to an isolated app copy."""
    composed = copy.copy(source_app)
    composed.router = copy.copy(source_app.router)
    composed.router.middleware_stack = composed.router.app
    composed.middleware_stack = None
    composed.router.routes = list(source_app.router.routes)
    composed.include_router(build_router())
    composed.openapi_schema = None
    return composed
