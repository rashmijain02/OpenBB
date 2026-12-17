"""Connector scheduling policy: windows, backoff, stuck runs (FS-036, #1577).

Pure policy used by the FS-023 worker (:mod:`.worker`); no I/O except the
small atomic schedule-state file. PRD 11.5 and 16:

* **Windows.** A routine daily run re-reads a trailing 30-calendar-day
  activity window; a weekly run reconciles 90 days; a monthly run (and the
  first run, or one requested on demand) reconciles all provider-accessible
  history in chunks, newest first, resuming from a saved cursor. Windows
  overlap on purpose: duplicates are absorbed by the mirror's idempotent
  page storage, so late and corrected activity is seen again.
* **Backoff.** Failed, incomplete or skipped (``in_flight``) runs retry with
  exponential backoff and jitter, capped at six hours. A kill-switch stop
  (``blocked``/``paused``/``cancelled``) never retries: it waits for the
  next scheduled slot, which asks the control gate again.
* **Stuck runs.** :data:`STUCK_AFTER` (30 minutes without progress) is both
  the in-process watchdog limit (:class:`Watchdog`) and the mirror's
  stale-heartbeat takeover limit, so another claimer can recover a crashed
  or hung run only after the same timeout and only through the mirror's
  ``GET_LOCK`` + locking-read claim.
* **Recent data first.** Every data run reads the trailing window (30 days,
  or 90 on the weekly reconcile) with all resources *before* any full
  reconcile chunk, so an old chunk can never starve recent data.
* **Known gaps.** A full-reconcile chunk that comes back ``incomplete``
  :data:`GAP_AFTER_ATTEMPTS` times in a row is recorded as a known gap (kept
  in the state file, counted in health) and the cursor moves past it. A gap
  is never counted complete: its mirror coverage rows stay ``incomplete``
  and, being incomplete, never set the complete-through watermark.
* **State.** The state file holds timestamps, dates, counts and codes only.
  Dates later than now (plus :data:`CLOCK_SKEW`) are treated as absent, so a
  tampered file cannot suppress runs. If the file cannot be written, the
  worker keeps the state in memory (memory wins) and reports unhealthy.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("portfolio_utils.snaptrade.schedule")

__all__ = [
    "BACKOFF_BASE",
    "BACKOFF_CAP",
    "CLOCK_SKEW",
    "GAP_AFTER_ATTEMPTS",
    "MAX_GAPS",
    "FULL_CHUNK_DAYS",
    "FULL_EVERY",
    "FULL_HISTORY_DAYS",
    "INCREMENTAL_DAYS",
    "KINDS",
    "MAX_STATUS_POLL_HOURS",
    "RECONCILE_DAYS",
    "NON_STRIKE_REASONS",
    "RECONCILE_EVERY",
    "add_gap",
    "newer_full_progress",
    "reconcile_due",
    "subtract_range",
    "RETRYABLE",
    "STUCK_AFTER",
    "ScheduleState",
    "ScheduleStateFile",
    "Watchdog",
    "Window",
    "backoff",
    "plan_kind",
    "plan_windows",
]

INCREMENTAL_DAYS = 30
RECONCILE_DAYS = 90
#: "All accessible history" upper bound; SnapTrade serves at most this much.
FULL_HISTORY_DAYS = 3650
FULL_CHUNK_DAYS = 365
RECONCILE_EVERY = timedelta(days=7)
#: Failure reasons that say nothing about the chunk itself (throttled, slow): never strikes.
NON_STRIKE_REASONS = frozenset({"rate_limited", "timeout"})
FULL_EVERY = timedelta(days=30)
#: PRD 16: stop a run after 30 minutes without progress.
STUCK_AFTER = timedelta(minutes=30)
BACKOFF_BASE = timedelta(minutes=15)
BACKOFF_CAP = timedelta(hours=6)
MAX_STATUS_POLL_HOURS = 6
GAP_AFTER_ATTEMPTS = 3
MAX_GAPS = 50
CLOCK_SKEW = timedelta(minutes=5)
KINDS = ("incremental", "reconcile_90", "full")
#: Outcomes that retry with backoff (a kill-switch stop never does).
RETRYABLE = frozenset({"failed", "incomplete", "in_flight"})


@dataclass(frozen=True)
class Window:
    """One activity window (inclusive dates)."""

    kind: str
    start: date
    end: date


def plan_kind(state: ScheduleState, now: datetime, requested: str = "auto") -> str:
    """Choose the window kind for a data run.

    A full reconcile already in progress (cursor set) is resumed first; the
    first run and a monthly-due run are full; a weekly-due run is 90 days.
    (The worker also widens any run, including an explicit ``incremental``, to
    90 days when a weekly reconcile is overdue.)
    """
    if requested != "auto":
        if requested not in KINDS:
            raise ValueError("unknown window kind")
        return requested
    if state.full_cursor is not None or state.last_full_at is None:
        return "full"
    if now - state.last_full_at >= FULL_EVERY:
        return "full"
    if state.last_reconcile_at is None or (
        now - state.last_reconcile_at >= RECONCILE_EVERY
    ):
        return "reconcile_90"
    return "incremental"


def reconcile_due(state: ScheduleState, now: datetime) -> bool:
    """Return True when a weekly 90-day reconcile is overdue (never before a first one).

    Lets a pending full reconcile still carry the weekly 90-day trailing window
    (#1620); a brand-new state keeps the plain recent window.
    """
    last = state.last_reconcile_at
    return last is not None and now - last >= RECONCILE_EVERY


def subtract_range(
    gaps: tuple[tuple[date, date], ...], start: date, end: date
) -> tuple[tuple[date, date], ...]:
    """Remove ``start..end`` (inclusive) from ``gaps``, keeping uncovered pieces.

    A gap that a later full run has re-fetched disappears; one only partly
    covered shrinks to the part still missing (the next chunk covers the rest).
    """
    kept: list[tuple[date, date]] = []
    for g_start, g_end in gaps:
        if g_end < start or g_start > end:
            kept.append((g_start, g_end))
            continue
        if g_start < start:
            kept.append((g_start, start - timedelta(days=1)))
        if g_end > end:
            kept.append((end + timedelta(days=1), g_end))
    return normalize_gaps(kept)


def normalize_gaps(
    gaps: Iterable[tuple[date, date]],
) -> tuple[tuple[date, date], ...]:
    """Return ``gaps`` sorted, deduplicated, with overlaps/adjacent ranges merged.

    Inverted ranges are swapped; at most :data:`MAX_GAPS` (the newest) are kept.
    """
    merged: list[tuple[date, date]] = []
    for first, last in sorted((min(g), max(g)) for g in gaps):
        if merged and first <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return tuple(merged[-MAX_GAPS:])


def add_gap(
    gaps: tuple[tuple[date, date], ...], start: date, end: date
) -> tuple[tuple[date, date], ...]:
    """Record ``start..end`` as a known gap (deduplicated and normalized)."""
    return normalize_gaps((*gaps, (start, end)))


def newer_full_progress(memory: ScheduleState, saved: ScheduleState) -> ScheduleState:
    """Take the full-reconcile progress from ``saved`` when it is newer (#1620).

    A ``once`` run in another process may have advanced the cursor, attempts and
    gaps; the daemon's older memory must not undo that and re-fetch history.
    Newer is judged by ``last_full_attempt_at``, which every full pass sets.
    """
    mine, theirs = memory.last_full_attempt_at, saved.last_full_attempt_at
    if theirs is None or (mine is not None and mine >= theirs):
        return memory
    return memory.with_(
        full_cursor=saved.full_cursor,
        chunk_attempts=saved.chunk_attempts,
        gaps=normalize_gaps((*memory.gaps, *saved.gaps)),  # union: keep memory-only
        last_full_attempt_at=theirs,
    )


def plan_windows(kind: str, today: date, cursor: date | None = None) -> list[Window]:
    """Return the windows for ``kind``; every window ends by yesterday.

    ``full`` yields :data:`FULL_CHUNK_DAYS` chunks, newest first, starting at
    ``cursor`` (the end of the next chunk still to fetch) when resuming.
    """
    end = today - timedelta(days=1)
    if kind == "incremental":
        return [Window(kind, end - timedelta(days=INCREMENTAL_DAYS - 1), end)]
    if kind == "reconcile_90":
        return [Window(kind, end - timedelta(days=RECONCILE_DAYS - 1), end)]
    if kind != "full":
        raise ValueError("unknown window kind")
    earliest = end - timedelta(days=FULL_HISTORY_DAYS - 1)
    # A cursor older than the accessible history (stale or tampered state)
    # restarts the reconcile; it never yields an empty "complete" plan.
    if cursor is None or cursor < earliest:
        cursor = end
    chunk_end = min(cursor, end)
    chunks: list[Window] = []
    while chunk_end >= earliest:
        start = max(earliest, chunk_end - timedelta(days=FULL_CHUNK_DAYS - 1))
        chunks.append(Window(kind, start, chunk_end))
        chunk_end = start - timedelta(days=1)
    return chunks


def backoff(failures: int, rng: Callable[[], float]) -> timedelta:
    """Exponential backoff with jitter: base * 2**(n-1), capped, 50-100 %."""
    if failures < 1:
        return timedelta(0)
    raw = BACKOFF_BASE * (2 ** min(failures - 1, 16))
    delay = min(raw, BACKOFF_CAP)
    jitter = 0.5 + 0.5 * min(max(float(rng()), 0.0), 1.0)
    return delay * jitter


class Watchdog:
    """No-progress detector for one run (PRD 16: stuck after 30 minutes).

    The shadow sync calls :meth:`progress` after every successful mirror
    heartbeat and asks :meth:`stop_reason` before every fetch.
    """

    def __init__(
        self,
        clock: Callable[[], datetime],
        timeout: timedelta = STUCK_AFTER,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        """Start the no-progress timer now."""
        self._clock = clock
        self._timeout = timeout
        self._on_progress = on_progress
        self._last = clock()

    def progress(self) -> None:
        """Record progress (resets the timer)."""
        self._last = self._clock()
        if self._on_progress is not None:
            self._on_progress()

    def stop_reason(self) -> str | None:
        """Return ``stuck`` once no progress was seen for the timeout."""
        if self._clock() - self._last >= self._timeout:
            return "stuck"
        return None


# -- persisted schedule state ------------------------------------------------------

_DATETIME_FIELDS = (
    "last_incremental_at",
    "last_reconcile_at",
    "last_full_at",
    "last_success_at",
    "last_status_at",
    "retry_at",
    "in_flight_since",
    "last_full_attempt_at",
)
_YEARS = range(2000, 2201)


@dataclass(frozen=True)
class ScheduleState:  # pylint: disable=too-many-instance-attributes
    """What the scheduler remembers across restarts (no financial data)."""

    last_incremental_at: datetime | None = None
    last_reconcile_at: datetime | None = None
    last_full_at: datetime | None = None
    last_success_at: datetime | None = None
    last_status_at: datetime | None = None
    retry_at: datetime | None = None
    in_flight_since: datetime | None = None
    last_full_attempt_at: datetime | None = None
    full_cursor: date | None = None
    failures: int = 0
    chunk_attempts: int = 0
    gaps: tuple[tuple[date, date], ...] = ()

    def with_(self, **changes: Any) -> ScheduleState:
        """Return a copy with ``changes``."""
        return replace(self, **changes)

    def clamped(self, now: datetime) -> tuple[ScheduleState, tuple[str, ...]]:
        """Drop dates later than ``now`` + skew (a retry may be <= cap ahead).

        Returns the clamped state and the names of the dropped fields.
        """
        limit = now + CLOCK_SKEW
        changes: dict[str, Any] = {}
        for name in _DATETIME_FIELDS:
            value = getattr(self, name)
            bound = limit + BACKOFF_CAP if name == "retry_at" else limit
            if value is not None and value > bound:
                changes[name] = None
        if self.full_cursor is not None and self.full_cursor > limit.date():
            changes["full_cursor"] = None
        if not changes:
            return self, ()
        return replace(self, **changes), tuple(sorted(changes))

    def to_json(self) -> str:
        """Serialize (ISO timestamps)."""
        data = asdict(self)
        for name, value in data.items():
            if isinstance(value, (datetime, date)):
                data[name] = value.isoformat()
        data["gaps"] = [[a.isoformat(), b.isoformat()] for a, b in self.gaps]
        return json.dumps(data, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> ScheduleState:
        """Parse strictly; anything unexpected raises ``ValueError``."""
        data = json.loads(text)
        if not isinstance(data, dict) or set(data) - set(cls.__dataclass_fields__):
            raise ValueError("schedule state")
        values: dict[str, Any] = {}
        for name in _DATETIME_FIELDS:
            raw = data.get(name)
            if raw is not None:
                parsed = datetime.fromisoformat(str(raw))
                if parsed.tzinfo is None or parsed.year not in _YEARS:
                    raise ValueError("schedule state")
                values[name] = parsed
        cursor = data.get("full_cursor")
        if cursor is not None:
            values["full_cursor"] = date.fromisoformat(str(cursor))
            if values["full_cursor"].year not in _YEARS:
                raise ValueError("schedule state")
        for name in ("failures", "chunk_attempts"):
            number = data.get(name, 0)
            if isinstance(number, bool) or not isinstance(number, int):
                raise ValueError("schedule state")
            values[name] = max(0, min(number, 1000))
        raw_gaps = data.get("gaps", [])
        if not isinstance(raw_gaps, list) or len(raw_gaps) > MAX_GAPS:
            raise ValueError("schedule state")
        gaps = []
        for pair in raw_gaps:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("schedule state")
            start, end = (date.fromisoformat(str(x)) for x in pair)
            if start > end or start.year not in _YEARS or end.year not in _YEARS:
                raise ValueError("schedule state")
            gaps.append((start, end))
        values["gaps"] = tuple(gaps)
        return cls(**values)


class ScheduleStateFile:
    """Atomic, mode-600 JSON file holding the :class:`ScheduleState`.

    A missing or unreadable file starts from an empty state, which plans a
    full reconcile: safe, because windows overlap and storage is idempotent.
    """

    def __init__(self, path: Path) -> None:
        """Bind the path."""
        self.path = Path(path)

    def load(self) -> ScheduleState:
        """Return the saved state, or an empty one."""
        try:
            return ScheduleState.from_json(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ScheduleState()
        except (OSError, ValueError, TypeError, RecursionError):
            logger.warning("snaptrade schedule: state unreadable; starting fresh")
            return ScheduleState()

    def save(self, state: ScheduleState) -> bool:
        """Write atomically; return False (and log) when it could not."""
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(state.to_json())
            os.replace(tmp, self.path)
        except OSError:
            logger.warning("snaptrade schedule: state not writable")
            return False
        return True
