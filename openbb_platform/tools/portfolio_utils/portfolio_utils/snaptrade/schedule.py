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
* The state file holds timestamps, dates, counts and codes only.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("portfolio_utils.snaptrade.schedule")

__all__ = [
    "BACKOFF_BASE",
    "BACKOFF_CAP",
    "FULL_CHUNK_DAYS",
    "FULL_EVERY",
    "FULL_HISTORY_DAYS",
    "INCREMENTAL_DAYS",
    "KINDS",
    "MAX_STATUS_POLL_HOURS",
    "RECONCILE_DAYS",
    "RECONCILE_EVERY",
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
FULL_EVERY = timedelta(days=30)
#: PRD 16: stop a run after 30 minutes without progress.
STUCK_AFTER = timedelta(minutes=30)
BACKOFF_BASE = timedelta(minutes=15)
BACKOFF_CAP = timedelta(hours=6)
MAX_STATUS_POLL_HOURS = 6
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
)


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
    full_cursor: date | None = None
    failures: int = 0

    def with_(self, **changes: Any) -> ScheduleState:
        """Return a copy with ``changes``."""
        return replace(self, **changes)

    def to_json(self) -> str:
        """Serialize (ISO timestamps)."""
        data = asdict(self)
        for name, value in data.items():
            if isinstance(value, (datetime, date)):
                data[name] = value.isoformat()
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
                if parsed.tzinfo is None or not 2000 <= parsed.year <= 2200:
                    raise ValueError("schedule state")
                values[name] = parsed
        cursor = data.get("full_cursor")
        if cursor is not None:
            values["full_cursor"] = date.fromisoformat(str(cursor))
            if not 2000 <= values["full_cursor"].year <= 2200:
                raise ValueError("schedule state")
        failures = data.get("failures", 0)
        if isinstance(failures, bool) or not isinstance(failures, int):
            raise ValueError("schedule state")
        values["failures"] = max(0, min(failures, 1000))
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

    def save(self, state: ScheduleState) -> None:
        """Write atomically (I/O errors are logged, never raised)."""
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(state.to_json())
            os.replace(tmp, self.path)
        except OSError:
            logger.warning("snaptrade schedule: state not writable")
