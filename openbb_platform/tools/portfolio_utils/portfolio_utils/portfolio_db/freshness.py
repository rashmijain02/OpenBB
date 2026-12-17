"""Shared freshness thresholds for SnapTrade-sourced data (PRD 16, FS-036 #1577).

One definition for the connector worker (FS-036), the DB-only read API
(FS-019) and the Fidelity connection panel (FS-025): warn after 36 hours
without a newer provider sync, escalate after 72 hours. These are local
operational expectations, not vendor SLAs.

This module is pure (no I/O) and lives outside ``portfolio_utils.snaptrade``
so reader packages may import it without reaching the worker adapter.
"""

from __future__ import annotations

from datetime import datetime, timedelta

__all__ = ["ESCALATE_AFTER", "WARN_AFTER", "classify"]

#: PRD 16: warn after 36 hours without a newer provider sync.
WARN_AFTER = timedelta(hours=36)
#: PRD 16: escalate after 72 hours.
ESCALATE_AFTER = timedelta(hours=72)


def classify(last_success: datetime | None, now: datetime) -> str:
    """Return ``fresh``, ``warn``, ``escalate`` or ``unknown`` (never synced).

    Boundaries are inclusive (``>=``): data exactly 36 hours old already
    warns and exactly 72 hours old escalates. Consumers (e.g. the FS-025
    panel) must import these constants and keep the same ``>=`` rule.
    A timestamp in the future is not trusted as fresh; it reads ``unknown``.
    """
    if last_success is None:
        return "unknown"
    age = now - last_success
    if age < timedelta(0):
        return "unknown"
    if age >= ESCALATE_AFTER:
        return "escalate"
    if age >= WARN_AFTER:
        return "warn"
    return "fresh"
