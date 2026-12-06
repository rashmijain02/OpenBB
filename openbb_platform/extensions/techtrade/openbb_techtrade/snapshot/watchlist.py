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

import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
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
#: The resolved default watchlist (symbols and tags) the job last scored, so a
#: widget can list it without reading the owner config (AC-18 #1509).
WATCHLIST_SET_DATASET = "techtrade.watchlistset"
WATCHLIST_SET_KEY = canonical_key("list=default")
#: Owner-config store (AC-02) and household the default watchlist comes from.
OWNER_CONFIG_DATABASE_ENV = "IMPORT_WIZARD_MYSQL_DATABASE"
WATCHLIST_HOUSEHOLD_ENV = "TECHTRADE_WATCHLIST_HOUSEHOLD"
DEFAULT_HOUSEHOLD = "household"
WATCHLIST_SOURCES = ("owner_config", "env", "none")

logger = logging.getLogger(__name__)
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MAX_TAGS = 5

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


@dataclass(frozen=True)
class WatchlistEntry:
    """One default watchlist symbol with its owner tags."""

    symbol: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedWatchlist:
    """The default watchlist and where it came from (counts only, no notes)."""

    entries: tuple[WatchlistEntry, ...]
    source: str
    truncated: int = 0
    invalid: int = 0

    @property
    def symbols(self) -> list[str]:
        """Return the symbols in order."""
        return [entry.symbol for entry in self.entries]


ConfigReader = Callable[[], "list[Mapping[str, Any]] | None"]


def owner_config_watchlist(
    target: Any, household: str, as_of: date
) -> list[dict[str, Any]] | None:
    """Return the ``watchlist`` items of the AC-02 version in force, or ``None``.

    ``None`` means no configuration version is in force (or it holds no
    watchlist), so the caller falls back to the environment list.
    """
    # pylint: disable=import-outside-toplevel
    from portfolio_utils.import_wizard import config_store

    items = config_store.items_in_force(
        target, household, as_of.isoformat(), kind="watchlist"
    )
    payloads = [dict(item["payload"]) for item in items]
    return payloads or None


def _read_owner_config_watchlist() -> list[dict[str, Any]] | None:
    """Read the owner watchlist from the configured AC-02 store (read-only)."""
    database = os.environ.get(OWNER_CONFIG_DATABASE_ENV, "").strip()
    if not database:
        return None
    # pylint: disable=import-outside-toplevel
    from portfolio_utils.import_wizard.publish import mysql_target

    household = os.environ.get(WATCHLIST_HOUSEHOLD_ENV, "").strip() or DEFAULT_HOUSEHOLD
    return owner_config_watchlist(
        mysql_target(database), household, datetime.now(timezone.utc).date()
    )


def _entry(raw: Mapping[str, Any]) -> WatchlistEntry | None:
    try:
        (symbol,) = normalize_watchlist_symbols([str(raw.get("symbol") or "")])
    except ValueError:
        return None
    tags = raw.get("tags") or []
    if not isinstance(tags, list):
        return None
    clean = tuple(str(tag) for tag in tags if _TAG_RE.match(str(tag)))
    return WatchlistEntry(symbol, clean[:_MAX_TAGS])


def resolve_default_watchlist(
    config_reader: ConfigReader | None = None,
) -> ResolvedWatchlist:
    """Resolve the job's default watchlist: owner config, else the env list.

    At most :data:`MAX_WATCHLIST_SYMBOLS` names are kept (the rest are counted
    as ``truncated``); invalid config symbols are skipped and counted.
    """
    reader = config_reader or _read_owner_config_watchlist
    try:
        items = reader()
    except Exception:  # noqa: BLE001 - an unavailable store falls back to env
        logger.warning("owner watchlist config unavailable; using the env list")
        items = None
    source = "owner_config"
    if not items:
        raw = os.environ.get(WATCHLIST_SYMBOLS_ENV) or ""
        items = [{"symbol": part} for part in raw.split(",") if part.strip()]
        source = "env" if items else "none"
    entries: list[WatchlistEntry] = []
    seen: set[str] = set()
    invalid = 0
    for item in items:
        entry = _entry(item) if isinstance(item, Mapping) else None
        if entry is None:
            invalid += 1
            continue
        if entry.symbol not in seen:
            seen.add(entry.symbol)
            entries.append(entry)
    truncated = max(0, len(entries) - MAX_WATCHLIST_SYMBOLS)
    if truncated:
        logger.warning("watchlist capped: %d symbols beyond the cap", truncated)
    return ResolvedWatchlist(
        entries=tuple(entries[:MAX_WATCHLIST_SYMBOLS]),
        source=source,
        truncated=truncated,
        invalid=invalid,
    )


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


class WatchlistSetAdapter:
    """Snapshot adapter: the resolved default watchlist as one manifest row."""

    name = WATCHLIST_SET_DATASET
    calendar_name = WATCHLIST_CALENDAR

    def __init__(self, resolved: ResolvedWatchlist) -> None:
        """Bind the resolved watchlist (already capped and validated)."""
        if not resolved.entries:
            raise ValueError("an empty watchlist has no manifest")
        self._resolved = resolved

    def entity_keys(self) -> list[str]:
        """Return the single manifest key."""
        return [WATCHLIST_SET_KEY]

    def compute(self, entity_key: str, as_of_session: date) -> ComputedSnapshot:
        """Build the manifest payload for ``as_of_session``."""
        # pylint: disable=import-outside-toplevel
        from openbb_techtrade.snapshot.refresh import ComputedSnapshot

        if canonical_key(entity_key) != WATCHLIST_SET_KEY:
            raise ValueError("not the watchlist manifest key")
        rows = [
            {"symbol": entry.symbol, "tags": list(entry.tags)}
            for entry in self._resolved.entries
        ]
        payload = {
            "rows": rows,
            "source": self._resolved.source,
            "truncated": self._resolved.truncated,
            "invalid": self._resolved.invalid,
            "as_of_session": as_of_session.isoformat(),
            "exchange_calendar": self.calendar_name,
        }
        return ComputedSnapshot(
            payload=payload,
            inputs={
                "rows": rows,
                "source": self._resolved.source,
                "as_of_session": as_of_session.isoformat(),
            },
            engine_version=_engine_version(),
            payload_schema_version="1",
            row_count=len(rows),
        )


def _valid_manifest_row(item: object) -> bool:
    if not isinstance(item, Mapping) or set(item) != {"symbol", "tags"}:
        return False
    symbol, tags = item.get("symbol"), item.get("tags")
    return (
        isinstance(symbol, str)
        and bool(_SYMBOL_RE.match(symbol))
        and isinstance(tags, list)
        and len(tags) <= _MAX_TAGS
        and all(isinstance(tag, str) and _TAG_RE.match(tag) for tag in tags)
    )


# pylint: disable=too-many-return-statements
def validate_watchlist_set_snapshot(  # noqa: PLR0911 - stable refusal reasons
    row: SnapshotRow, previous: SnapshotRow | None = None
) -> ValidationResult:
    """Refuse a malformed watchlist manifest before it can become LIVE."""
    del previous
    baseline = default_validator(row)
    if not baseline.ok:
        return baseline
    if canonical_key(row.entity_key) != WATCHLIST_SET_KEY:
        return ValidationResult(False, "not the watchlist manifest key")
    required = {"rows", "source", "as_of_session", "exchange_calendar"}
    missing = sorted(required - row.payload.keys())
    if missing:
        return ValidationResult(False, f"missing metadata: {', '.join(missing)}")
    if row.payload["source"] not in WATCHLIST_SOURCES:
        return ValidationResult(False, "unknown watchlist source")
    try:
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
    if len(rows) > MAX_WATCHLIST_SYMBOLS:
        return ValidationResult(False, "manifest exceeds the watchlist cap")
    if not all(_valid_manifest_row(item) for item in rows):
        return ValidationResult(False, "manifest rows need a symbol and tag list")
    if len({item["symbol"] for item in rows}) != len(rows):
        return ValidationResult(False, "duplicate manifest symbols")
    return ValidationResult(True)


# pylint: enable=too-many-return-statements
