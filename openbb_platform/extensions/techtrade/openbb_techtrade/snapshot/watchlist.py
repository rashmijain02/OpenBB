"""Bounded per-symbol watchlist signal snapshots (#209, consumed by AC-18 #1509).

The segment datasets (``techtrade.signals`` and friends) only cover each GICS
segment's ranked movers, so an arbitrary watchlist name usually has no row.
This dataset fills that gap: a scheduled job scores at most
:data:`MAX_WATCHLIST_SYMBOLS` explicit symbols with the confluence engine and
publishes one snapshot per symbol through the canonical
:class:`~openbb_techtrade.snapshot.refresh.SnapshotRefreshOrchestrator`. The
rows land in the existing generic ``pi_eod_snapshot`` tables (MySQL by default,
SQLite fallback), so no new table or migration is needed.

Widgets read the LIVE row per ``symbol=<ticker>`` key and never compute.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import TYPE_CHECKING, Any

from openbb_techtrade.models import MoverSignal
from openbb_techtrade.snapshot.semantics import (
    validate_calendar_name,
    validate_exchange_session,
)
from openbb_techtrade.snapshot.store import (
    SnapshotRow,
    ValidationResult,
    canonical_key,
    default_validator,
)

if TYPE_CHECKING:  # refresh -> registry -> this module; import lazily at runtime
    from openbb_techtrade.snapshot.refresh import ComputedSnapshot

#: Dataset name. It has no underscore on purpose: ``canonical_key`` would
#: rewrite an underscore to a space.
WATCHLIST_DATASET = "techtrade.watchlist"
#: Hard cap on symbols per refresh (AC-18: "at most 25 watchlist names").
MAX_WATCHLIST_SYMBOLS = 25
#: Optional comma-separated default symbol list for the scheduled job.
WATCHLIST_SYMBOLS_ENV = "TECHTRADE_WATCHLIST_SYMBOLS"
WATCHLIST_CALENDAR = "XNYS"

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_REQUIRED_FIELDS = frozenset({"rows", "symbol", "as_of_session", "exchange_calendar"})

SignalFn = Callable[[str, date, str], list[MoverSignal]]


def normalize_watchlist_symbols(symbols: Iterable[str]) -> list[str]:
    """Upper-case, de-duplicate and validate symbols; enforce the 25-name cap."""
    normalized: list[str] = []
    for raw in symbols:
        symbol = str(raw).strip().upper()
        if not symbol:
            continue
        if not _SYMBOL_RE.match(symbol):
            raise ValueError("invalid watchlist symbol")
        if symbol not in normalized:
            normalized.append(symbol)
    if len(normalized) > MAX_WATCHLIST_SYMBOLS:
        raise ValueError(
            f"watchlist refresh accepts at most {MAX_WATCHLIST_SYMBOLS} symbols"
        )
    return normalized


def watchlist_entity_key(symbol: str) -> str:
    """Return the canonical snapshot key for one watchlist symbol."""
    normalized = normalize_watchlist_symbols([symbol])
    if len(normalized) != 1:
        raise ValueError("invalid watchlist symbol")
    return canonical_key(f"symbol={normalized[0]}")


def symbol_from_entity_key(entity_key: str) -> str:
    """Invert :func:`watchlist_entity_key` (keys are stored case-folded)."""
    field_name, _, value = canonical_key(entity_key).partition("=")
    if field_name != "symbol" or not value:
        raise ValueError("not a watchlist entity key")
    return value.upper()


def signal_to_row(signal: MoverSignal) -> dict[str, Any]:
    """Flatten a confluence signal into a JSON-safe row with its votes."""
    votes = [
        {
            "family": vote.family,
            "name": vote.name,
            "vote": float(vote.vote),
            "weight": float(vote.weight),
        }
        for vote in signal.votes
    ]
    return {
        "symbol": signal.symbol.upper(),
        "as_of": signal.as_of.isoformat(),
        "score": float(signal.score),
        "direction": signal.direction,
        "long_votes": sum(1 for vote in votes if vote["vote"] > 0),
        "short_votes": sum(1 for vote in votes if vote["vote"] < 0),
        "flat_votes": sum(1 for vote in votes if vote["vote"] == 0),
        "votes": votes,
    }


def _default_signal(symbol: str, session: date, preset: str) -> list[MoverSignal]:
    """Score one symbol with the live engine (fmp_cached OHLCV, read-only)."""
    # pylint: disable=import-outside-toplevel
    from openbb_techtrade.engine.signals import build_signals

    return build_signals(symbols=[symbol], preset=preset, as_of=session)


def _engine_version() -> str:
    # pylint: disable=import-outside-toplevel
    from openbb_techtrade.snapshot.adapters import _engine_version as version

    return version()


class WatchlistSignalsAdapter:
    """Snapshot adapter: one confluence-signal snapshot per watchlist symbol."""

    name = WATCHLIST_DATASET
    calendar_name = WATCHLIST_CALENDAR

    def __init__(
        self,
        symbols: Iterable[str],
        *,
        preset: str = "trend_follow",
        signal_fn: SignalFn | None = None,
    ) -> None:
        """Bind a bounded symbol list, a preset and an optional compute seam."""
        self._symbols = normalize_watchlist_symbols(symbols)
        self._preset = preset
        self._signal_fn = signal_fn

    def entity_keys(self) -> list[str]:
        """Return one canonical key per symbol."""
        return [watchlist_entity_key(symbol) for symbol in self._symbols]

    def compute(self, entity_key: str, as_of_session: date) -> ComputedSnapshot:
        """Score one symbol for ``as_of_session`` and build its payload."""
        # pylint: disable=import-outside-toplevel
        from openbb_techtrade.snapshot.refresh import ComputedSnapshot

        symbol = symbol_from_entity_key(entity_key)
        signal_fn = self._signal_fn or _default_signal
        rows = [
            signal_to_row(signal)
            for signal in signal_fn(symbol, as_of_session, self._preset)
            if signal.symbol.upper() == symbol
        ]
        if not rows:
            raise RuntimeError("no signal computed for watchlist symbol")
        payload = {
            "rows": rows,
            "symbol": symbol,
            "as_of_session": as_of_session.isoformat(),
            "exchange_calendar": self.calendar_name,
            "preset": self._preset,
        }
        return ComputedSnapshot(
            payload=payload,
            inputs={
                "symbol": symbol,
                "as_of_session": as_of_session.isoformat(),
                "preset": self._preset,
            },
            engine_version=_engine_version(),
            payload_schema_version="1",
            row_count=len(rows),
        )


def _valid_score(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and -1.0 <= float(value) <= 1.0
    )


# pylint: disable=too-many-return-statements
def validate_watchlist_snapshot(  # noqa: PLR0911 - stable refusal reasons
    row: SnapshotRow, previous: SnapshotRow | None = None
) -> ValidationResult:
    """Refuse malformed watchlist payloads before they can become LIVE."""
    del previous
    baseline = default_validator(row)
    if not baseline.ok:
        return baseline
    missing = sorted(_REQUIRED_FIELDS - row.payload.keys())
    if missing:
        return ValidationResult(False, f"missing metadata: {', '.join(missing)}")
    symbol = str(row.payload["symbol"])
    try:
        if symbol_from_entity_key(row.entity_key) != symbol:
            return ValidationResult(False, "payload symbol does not match key")
        payload_session = date.fromisoformat(str(row.payload["as_of_session"]))
        calendar_name = validate_calendar_name(str(row.payload["exchange_calendar"]))
        validate_exchange_session(payload_session, calendar_name)
    except ValueError as exc:
        return ValidationResult(False, str(exc))
    if payload_session != row.as_of_session:
        return ValidationResult(False, "payload session does not match snapshot")
    rows = row.payload["rows"]
    if not isinstance(rows, list) or not rows:
        return ValidationResult(False, "rows must be a non-empty list")
    if row.row_count is not None and row.row_count != len(rows):
        return ValidationResult(False, "row_count does not match payload rows")
    for item in rows:
        if not isinstance(item, Mapping) or item.get("symbol") != symbol:
            return ValidationResult(False, "row symbol does not match payload")
        if not _valid_score(item.get("score")):
            return ValidationResult(False, "score must be finite in [-1, 1]")
        if not isinstance(item.get("votes"), list):
            return ValidationResult(False, "votes must be a list")
    return ValidationResult(True)


# pylint: enable=too-many-return-statements
