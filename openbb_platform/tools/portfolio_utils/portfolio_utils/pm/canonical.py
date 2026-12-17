"""Portfolio Manager reader over the effective canonical generation (#1574).

Reads ``compat_portfolio_positions`` (the #1569 projection of the **effective**
positions generation of each account in ``openbb_portfolio``) and hands the PM
rollup :class:`~portfolio_utils.pm.rollup.Position` rows plus a
:class:`Provenance` record. DB-only: it never imports the SnapTrade adapter and
never calls a broker.

Rules (PRD 12.2 PM rows, FR-036):

* **One generation per account, never mixed.** The view already restricts each
  account to its effective generation; a result carrying two generations of
  one account (a view or publisher fault) is refused, never summed
  (``cache_state`` ``conflict``).
* **Coverage is loud.** No rows is ``miss`` (not "an empty household"); a
  ``partial`` / ``legacy_unverified`` generation is ``partial``; an
  unreadable store is ``unavailable``; an account whose generation is dated
  after ``as_of`` is excluded and also makes the read ``partial`` when others
  remain. :attr:`Provenance.blocking` is true for all of those: drift and
  rebalance must not show confident output.
* **Unknown is not zero.** A value whose state is not ``value`` is ``None``.
* **Privacy.** Provenance is stamped ``private_no_model`` and carries masked
  account labels, generation numbers and completeness only, no amounts.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from portfolio_utils import ai_privacy

from .rollup import Position, mask_label

LOG = logging.getLogger("portfolio_utils.pm")

VIEW = "compat_portfolio_positions"
DEFAULT_STALE_AFTER = timedelta(hours=36)  # PRD 16, as the read service
PRIVATE_SOURCE = "openbb_portfolio"
_BLOCKING = frozenset({"miss", "partial", "unavailable", "conflict"})
_SQL = (
    "SELECT account_id, generation_id, generation_no, source_kind, completeness, "  # noqa: S608
    "snapshot_date, observed_at, account_name, symbol, current_value, "
    f"current_value_state FROM {VIEW} WHERE owner_id = %s"
)


@dataclass(frozen=True)
class Provenance:
    """Source, as-of, coverage and cache state of one canonical read."""

    cache_state: str  # hit, stale, miss, partial, conflict, unavailable
    source: str = PRIVATE_SOURCE
    as_of: str | None = None  # oldest account snapshot date
    coverage: tuple[dict[str, Any], ...] = ()
    excluded_after_as_of: int = 0

    @property
    def blocking(self) -> bool:
        """True when drift/rebalance must not present confident output."""
        return self.cache_state in _BLOCKING

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready (masked labels, no amounts), private/no-model."""
        return {
            "source": self.source,
            "cache_state": self.cache_state,
            "as_of": self.as_of,
            "coverage": [dict(c) for c in self.coverage],
            "excluded_after_as_of": self.excluded_after_as_of,
            ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
        }


@dataclass
class CanonicalRead:
    """Positions of the effective generations plus their provenance."""

    positions: list[Position] = field(default_factory=list)
    provenance: Provenance = field(default_factory=lambda: Provenance("miss"))

    @property
    def positions_as_of(self) -> str | None:
        """Oldest account snapshot date (the rollup's ``positions_as_of``)."""
        return self.provenance.as_of


def _day(value: Any) -> str:
    return str(value)[:10]


def _instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _value(raw: Any, state: Any) -> float | None:
    if state != "value" or raw is None:
        return None
    try:
        return float(str(raw))
    except ValueError:
        return None


class CanonicalPositions:
    """Reads the effective positions generations of one owner."""

    def __init__(
        self,
        target: Any,
        owner_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
        stale_after: timedelta = DEFAULT_STALE_AFTER,
    ) -> None:
        """``target`` offers ``read_rows(sql, params)`` (``%s`` placeholders)."""
        self._target = target
        self._owner = owner_id
        self._clock = clock or (lambda: datetime.now(timezone.utc).replace(tzinfo=None))
        self._stale_after = stale_after

    def read(self, as_of: str) -> CanonicalRead:
        """Positions of each account's effective generation dated <= ``as_of``."""
        try:
            rows = self._target.read_rows(_SQL, (self._owner,))
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("canonical positions unavailable: %s", type(exc).__name__)
            return CanonicalRead(provenance=Provenance("unavailable"))
        by_account: dict[str, list[tuple]] = defaultdict(list)
        for row in rows:
            by_account[str(row[0])].append(row)
        if not by_account:
            return CanonicalRead(provenance=Provenance("miss"))
        for acct_rows in by_account.values():
            if len({r[1] for r in acct_rows}) > 1:  # never sum two generations
                LOG.warning("canonical read refused: mixed generations")
                return CanonicalRead(provenance=Provenance("conflict"))
        return self._build(by_account, as_of)

    def _build(self, by_account: dict[str, list[tuple]], as_of: str) -> CanonicalRead:
        positions: list[Position] = []
        coverage: list[dict[str, Any]] = []
        sources: set[str] = set()
        days: list[str] = []
        excluded = 0
        partial = False
        stale = False
        reference = self._clock()
        current = _day(as_of) >= reference.date().isoformat()
        for acct_rows in by_account.values():
            first = acct_rows[0]
            day = _day(first[5])
            if day > _day(as_of):
                excluded += 1
                continue
            days.append(day)
            sources.add(str(first[3]))
            completeness = str(first[4])
            partial = partial or completeness in ("partial", "legacy_unverified")
            seen = _instant(first[6])
            stale = stale or bool(
                current and seen and reference - seen > self._stale_after
            )
            label = str(first[7] or "")
            coverage.append(
                {
                    "account": mask_label(label) or "",
                    "generation_no": first[2],
                    "completeness": completeness,
                }
            )
            positions += self._positions(label, day, acct_rows)
        if not days:
            return CanonicalRead(
                provenance=Provenance("miss", excluded_after_as_of=excluded)
            )
        state = "partial" if partial or excluded else ("stale" if stale else "hit")
        source = ",".join(sorted(sources))
        coverage.sort(key=lambda c: c["account"])
        return CanonicalRead(
            positions,
            Provenance(state, source, min(days), tuple(coverage), excluded),
        )

    @staticmethod
    def _positions(label: str, day: str, rows: list[tuple]) -> list[Position]:
        agg: dict[str, list[Any]] = {}
        for row in rows:
            val = _value(row[9], row[10])
            slot = agg.setdefault(str(row[8]), [0.0, 0, False])
            slot[0] += val or 0.0
            slot[1] += 1
            slot[2] = slot[2] or val is None
        return [
            Position(
                label,
                sym,
                None if unknown else round(total, 2),
                n,
                day,
                PRIVATE_SOURCE,
            )
            for sym, (total, n, unknown) in sorted(agg.items())
        ]


__all__ = ["CanonicalPositions", "CanonicalRead", "Provenance"]
