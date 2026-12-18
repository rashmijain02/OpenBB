"""The one freshness rule and vocabulary for portfolio data (PRD 16, #1577, #1691).

One definition for the connector worker (FS-036), the canonical read API
(FS-019), the SnapTrade mirror read API (MAPI), the Fidelity connection panel
(FS-025), the advisor account widgets, the PM canonical reader and the metrics
exporter: warn after 36 hours without a newer provider sync, escalate after
72 hours. These are local operational expectations, not vendor SLAs.

Vocabulary (:data:`STATES`):

* ``fresh``: younger than the warn threshold;
* ``warn``: at or past the warn threshold (``>=``);
* ``escalate``: at or past the escalate threshold (``>=``);
* ``unknown``: never synced, or a timestamp in the future (not trusted).

"Stale" is not a separate class: it is the display and ``cache_state`` word for
``warn`` or ``escalate`` (:func:`is_stale`). Surfaces may add their own
non-freshness states (the panel's ``never``, the advisor's ``unavailable``) but
must derive every freshness answer from :func:`classify`.

Accounts refreshed on a day cadence (advisor register rows) use the same rule
with :func:`cadence_thresholds`, so there is no second comparison anywhere.

This module is pure (no I/O) and lives outside ``portfolio_utils.snaptrade``
so reader packages may import it without reaching the worker adapter.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

__all__ = [
    "ESCALATE",
    "ESCALATE_AFTER",
    "FRESH",
    "STALE_STATES",
    "STATES",
    "UNKNOWN",
    "WARN",
    "WARN_AFTER",
    "cadence_thresholds",
    "classify",
    "is_stale",
    "stale_warnings",
]

#: PRD 16: warn after 36 hours without a newer provider sync.
WARN_AFTER = timedelta(hours=36)
#: PRD 16: escalate after 72 hours.
ESCALATE_AFTER = timedelta(hours=72)

FRESH, WARN, ESCALATE, UNKNOWN = "fresh", "warn", "escalate", "unknown"
#: The shared vocabulary, in increasing severity (``unknown`` last).
STATES = (FRESH, WARN, ESCALATE, UNKNOWN)
#: Classes a surface reports as "stale".
STALE_STATES = frozenset({WARN, ESCALATE})


def classify(
    last_success: datetime | None,
    now: datetime,
    *,
    warn_after: timedelta = WARN_AFTER,
    escalate_after: timedelta = ESCALATE_AFTER,
) -> str:
    """Return ``fresh``, ``warn``, ``escalate`` or ``unknown`` (never synced).

    Boundaries are inclusive (``>=``): data exactly 36 hours old already
    warns and exactly 72 hours old escalates. Consumers call this function;
    none keeps its own comparison. A timestamp in the future is not trusted
    as fresh; it reads ``unknown``. ``last_success`` and ``now`` must share a
    convention (both naive UTC or both aware).
    """
    if escalate_after < warn_after:
        raise ValueError("escalate_after must not be shorter than warn_after")
    if last_success is None:
        return UNKNOWN
    age = now - last_success
    if age < timedelta(0):
        return UNKNOWN
    if age >= escalate_after:
        return ESCALATE
    if age >= warn_after:
        return WARN
    return FRESH


def is_stale(state: str | None) -> bool:
    """Return ``True`` for ``warn`` and ``escalate``; ``unknown`` is not stale."""
    return state in STALE_STATES


def cadence_thresholds(cadence_days: int) -> tuple[timedelta, timedelta]:
    """Warn and escalate thresholds for data refreshed every ``cadence_days``.

    Day-dated data is fresh while its age in whole days is within the cadence;
    it warns from the first day past the cadence and escalates from the first
    day past two cadences. Pass the result to :func:`classify`.
    """
    days = max(int(cadence_days), 0)
    return timedelta(days=days + 1), timedelta(days=2 * days + 1)


def _hours(value: timedelta) -> int:
    return int(value.total_seconds() // 3600)


def stale_warnings(
    state: str,
    *,
    warn_after: timedelta = WARN_AFTER,
    escalate_after: timedelta = ESCALATE_AFTER,
    subject: str = "provider sync",
) -> list[dict[str, Any]]:
    """Return API ``warnings[]`` entries (``{code, message}``) for a class.

    ``warn`` gives ``stale``; ``escalate`` gives ``stale`` and
    ``stale_escalated``; ``fresh`` and ``unknown`` give none.
    """
    if not is_stale(state):
        return []
    out = [
        {
            "code": "stale",
            "message": f"no newer {subject} within {_hours(warn_after)} hours",
        }
    ]
    if state == ESCALATE:
        out.append(
            {
                "code": "stale_escalated",
                "message": f"no newer {subject} within {_hours(escalate_after)} "
                "hours",
            }
        )
    return out
