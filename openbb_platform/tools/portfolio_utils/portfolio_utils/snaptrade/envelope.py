"""Typed read envelope: completeness, coverage, freshness (FS-008, #1548).

Every multi-page or per-account read that a worker persists is wrapped in a
:class:`ReadEnvelope`. The envelope never lets a partial result pass as a
complete one:

* ``completeness`` is ``complete`` only when ``reasons`` is empty, and
  ``incomplete`` only with at least one :class:`IncompleteReason` (enforced
  in ``__post_init__``);
* ``coverage`` names which ``<op_id>:<account_id>`` resources were requested,
  fetched or failed, so a missing account is visible, not silently absent;
* ``freshness`` keeps a 200 from a disabled connection **stale**: SnapTrade
  keeps serving the last cached state for a disabled connection (spec,
  ``BrokerageAuthorization.disabled``), so HTTP success is not freshness.
  Unknown connection state or a missing source timestamp is ``unknown``,
  never ``fresh``;
* ``rate_limit`` is the tracker snapshot after the read.

``data`` is excluded from ``repr`` so financial values never reach logs.
"""

from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..portfolio_db.freshness import WARN_AFTER
from .ratelimit import RateLimitState

__all__ = [
    "DEFAULT_MAX_AGE_SECONDS",
    "Completeness",
    "Coverage",
    "Freshness",
    "IncompleteReason",
    "ReadEnvelope",
    "assess_freshness",
    "combine",
    "connection_disabled",
    "resource_key",
]

#: PRD 16: warn after 36 hours without a newer provider sync (shared constant).
DEFAULT_MAX_AGE_SECONDS = int(WARN_AFTER.total_seconds())
#: Source timestamps further than this in the future are not trusted.
_FUTURE_TOLERANCE_SECONDS = 300


class Completeness(str, enum.Enum):
    """Whether the envelope holds the full result set."""

    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


class IncompleteReason(str, enum.Enum):
    """Why a result set is not complete."""

    MISSING_PAGE = "missing_page"
    TOTAL_MISMATCH = "total_mismatch"
    CURSOR_LOOP = "cursor_loop"
    PAGE_SIZE_ANOMALY = "page_size_anomaly"
    MAX_PAGES_EXCEEDED = "max_pages_exceeded"
    MALFORMED_PAGE = "malformed_page"
    FETCH_FAILED = "fetch_failed"
    NOT_FETCHED = "not_fetched"


class Freshness(str, enum.Enum):
    """How current the data is, independent of HTTP success."""

    FRESH = "fresh"
    STALE_DISABLED_CONNECTION = "stale_disabled_connection"
    STALE_AGED = "stale_aged"
    UNKNOWN = "unknown"


def resource_key(op_id: str, account_id: str) -> str:
    """Return the coverage key for one operation on one account."""
    return f"{op_id}:{account_id}"


@dataclass(frozen=True)
class Coverage:
    """Requested, fetched and failed resource keys."""

    requested: tuple[str, ...] = ()
    fetched: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def missing(self) -> tuple[str, ...]:
        """Return requested keys that were not fetched."""
        fetched = set(self.fetched)
        return tuple(k for k in self.requested if k not in fetched)


@dataclass(frozen=True, kw_only=True)
class ReadEnvelope:  # pylint: disable=too-many-instance-attributes
    """Result of a read with explicit completeness. ``repr`` hides ``data``."""

    op_id: str
    data: Any = field(repr=False)
    completeness: Completeness
    reasons: tuple[IncompleteReason, ...] = ()
    coverage: Coverage
    freshness: Freshness
    data_as_of: str | None = None
    pages: int = 0
    records: int | None = None
    expected_total: int | None = None
    attempts: int = 0
    rate_limit: RateLimitState = field(default_factory=RateLimitState)
    error_category: str | None = None

    def __post_init__(self) -> None:
        """Enforce: complete iff there is no reason."""
        if self.completeness is Completeness.COMPLETE and self.reasons:
            raise ValueError("a complete envelope cannot carry reasons")
        if self.completeness is Completeness.INCOMPLETE and not self.reasons:
            raise ValueError("an incomplete envelope needs a reason")

    def __str__(self) -> str:
        """Return the same payload-free text as ``repr``."""
        return repr(self)

    @property
    def is_complete(self) -> bool:
        """Return True only for a complete result set."""
        return self.completeness is Completeness.COMPLETE


def completeness_for(reasons: Sequence[IncompleteReason]) -> Completeness:
    """Return the completeness that matches ``reasons``."""
    return Completeness.INCOMPLETE if reasons else Completeness.COMPLETE


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def assess_freshness(
    *,
    connection_is_disabled: bool | None,
    data_as_of: str | None,
    now: float,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> Freshness:
    """Classify freshness. A disabled connection is stale even on HTTP 200."""
    if connection_is_disabled is True:
        return Freshness.STALE_DISABLED_CONNECTION
    if connection_is_disabled is not False:
        return Freshness.UNKNOWN
    as_of = _parse_timestamp(data_as_of)
    if as_of is None:
        return Freshness.UNKNOWN
    age = now - as_of
    if age < -_FUTURE_TOLERANCE_SECONDS:
        return Freshness.UNKNOWN
    # Inclusive, as the shared rule (portfolio_db.freshness, #1691).
    return Freshness.STALE_AGED if age >= max_age_seconds else Freshness.FRESH


def connection_disabled(connections: Any, authorization_id: str) -> bool | None:
    """Return a connection's ``disabled`` flag from ``GET /authorizations``.

    ``None`` when the payload is malformed, the connection is absent or the
    flag is not a boolean: unknown is never treated as enabled.
    """
    if not isinstance(connections, list):
        return None
    for item in connections:
        if isinstance(item, dict) and item.get("id") == authorization_id:
            flag = item.get("disabled")
            return flag if isinstance(flag, bool) else None
    return None


def combine(
    envelopes: Iterable[ReadEnvelope], *, requested: Iterable[str]
) -> ReadEnvelope:
    """Summarize several envelopes against the requested resource keys.

    The summary is complete only when every requested key was fetched by a
    complete envelope. ``data`` is the tuple of member envelopes.
    """
    members = tuple(envelopes)
    wanted = tuple(dict.fromkeys(requested))
    fetched: list[str] = []
    failed: list[str] = []
    reasons: list[IncompleteReason] = []
    for env in members:
        fetched.extend(env.coverage.fetched)
        failed.extend(env.coverage.failed)
        for reason in env.reasons:
            if reason not in reasons:
                reasons.append(reason)
    coverage = Coverage(
        requested=wanted,
        fetched=tuple(dict.fromkeys(k for k in fetched if k not in failed)),
        failed=tuple(dict.fromkeys(failed)),
    )
    if coverage.missing and IncompleteReason.NOT_FETCHED not in reasons:
        reasons.append(IncompleteReason.NOT_FETCHED)
    freshness = {env.freshness for env in members}
    overall = (
        freshness.pop() if len(freshness) == 1 else Freshness.UNKNOWN
    )  # mixed freshness is not one answer
    return ReadEnvelope(
        op_id="combined",
        data=members,
        completeness=completeness_for(reasons),
        reasons=tuple(reasons),
        coverage=coverage,
        freshness=overall,
        pages=sum(env.pages for env in members),
        attempts=sum(env.attempts for env in members),
        rate_limit=members[-1].rate_limit if members else RateLimitState(),
    )
