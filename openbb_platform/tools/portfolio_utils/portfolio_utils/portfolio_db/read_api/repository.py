"""SQL reads of the canonical read API (#1560, FS-019).

Every statement is a parameterised ``SELECT`` and every table it touches is
filtered on ``owner_id = %s`` (MySQL has no row-level security; this is the
mandatory owner predicate of data-model 1.3, checked by a SQL-text test).
Each request runs in one ``START TRANSACTION WITH CONSISTENT SNAPSHOT, READ
ONLY`` transaction, so the generation pointer and the rows of a page come from
the same snapshot, and is rolled back and closed afterwards.

Driver and connection failures become :class:`Unavailable` with no driver
text (hosts, SQL and values never reach the error or the log).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any

from .errors import ReadApiError, Unavailable

# Statements are assembled from the constant fragments below only; every value
# is a %s parameter (no identifier or user text is ever interpolated).
# ruff: noqa: S608

logger = logging.getLogger(__name__)

_ACCOUNT_COLUMNS = (
    "a.id, a.account_kind, a.institution, a.masked_label, a.base_currency, "
    "a.lifecycle"
)
_ACCOUNT_FROM = (
    "FROM accounts a JOIN owners o ON o.owner_id = %s AND o.id = a.owner_id "
    "AND o.status = 'active' WHERE a.owner_id = %s AND a.lifecycle <> 'excluded'"
)
# ``newer_published`` (#1640): generations of the same chain with a higher number
# published by the reference instant. A generation in force while a newer one
# exists is an owner rollback (the publishers never move the pointer back).
_GENERATION_SELECT = (
    "SELECT g.id, g.generation_no, g.snapshot_id, g.valid_as_of, g.published_at, "
    "g.superseded_at, s.completeness, s.row_count, s.source_kind, "
    "s.observed_at AS retrieved_at, s.valid_as_of AS source_as_of, "
    "(SELECT COUNT(*) FROM canonical_generations n WHERE n.owner_id = %s "
    "AND n.owner_id = g.owner_id AND n.account_id = g.account_id "
    "AND n.resource = g.resource AND n.generation_no > g.generation_no "
    "AND n.published_at <= %s) AS newer_published "
    "FROM canonical_generations g LEFT JOIN account_snapshots s "
    "ON s.owner_id = %s AND s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.account_id = %s AND g.resource = %s"
)
# #1643: as-known-at reads resolve the generation in force from the recorded
# in-force intervals (``canonical_generation_intervals``), never from the
# published_at/superseded_at window: a generation made effective again by a
# rollback or an erasure restore would reopen its window over later periods.
# An interval whose generation was erased has ``generation_id`` NULL: the row
# comes back with ``id`` NULL and ``erased_generation`` = 1.
_AS_OF_SELECT = (
    "SELECT g.id, g.generation_no, g.snapshot_id, g.valid_as_of, g.published_at, "
    "g.superseded_at, s.completeness, s.row_count, s.source_kind, "
    "s.observed_at AS retrieved_at, s.valid_as_of AS source_as_of, "
    "(SELECT COUNT(*) FROM canonical_generations n WHERE n.owner_id = %s "
    "AND n.owner_id = i.owner_id AND n.account_id = i.account_id "
    "AND n.resource = i.resource AND n.generation_no > g.generation_no "
    "AND n.published_at <= %s) AS newer_published, "
    "i.in_force_from, i.in_force_to, "
    "(i.generation_id IS NULL) AS erased_generation "
    "FROM canonical_generation_intervals i LEFT JOIN canonical_generations g "
    "ON g.owner_id = %s AND g.owner_id = i.owner_id AND g.id = i.generation_id "
    "LEFT JOIN account_snapshots s "
    "ON s.owner_id = %s AND s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "WHERE i.owner_id = %s AND i.account_id = %s AND i.resource = %s "
    "AND i.in_force_from <= %s AND (i.in_force_to IS NULL OR i.in_force_to > %s) "
    "ORDER BY i.in_force_from DESC, i.id DESC LIMIT 1"
)
_VSTATE_POSITION = ", ".join(
    f"p.{c}, p.{c}_state"
    for c in (
        "units",
        "price",
        "market_value",
        "cost_basis_total",
        "cost_basis_per_unit",
    )
)
_VSTATE_ACTIVITY = ", ".join(
    f"r.{c}, r.{c}_state"
    for c in (
        "units",
        "price",
        "amount",
        "fee",
        "commission",
        "accrued_interest",
        "fx_rate",
    )
)

QUERIES: dict[str, str] = {
    "accounts": f"SELECT {_ACCOUNT_COLUMNS} {_ACCOUNT_FROM} "
    "AND a.id > %s ORDER BY a.id LIMIT %s",
    "account": f"SELECT {_ACCOUNT_COLUMNS} {_ACCOUNT_FROM} AND a.id = %s",
    "generation_effective": f"{_GENERATION_SELECT} AND g.effective_marker = 1",
    "generation_as_of": _AS_OF_SELECT,
    "positions": "SELECT p.instrument_id, p.position_discriminator, p.row_kind, "
    f"{_VSTATE_POSITION}, p.currency, p.cash_equivalent, p.counted_in_cash, "
    "p.acquired_date, p.term, i.primary_symbol, i.kind AS instrument_kind, "
    "i.description AS instrument_description, i.analytics_support "
    "FROM position_snapshots p JOIN instruments i "
    "ON i.owner_id = %s AND i.owner_id = p.owner_id AND i.id = p.instrument_id "
    "WHERE p.owner_id = %s AND p.snapshot_id = %s "
    "AND (p.instrument_id, p.position_discriminator) > (%s, %s) "
    "ORDER BY p.instrument_id, p.position_discriminator LIMIT %s",
    "balances": "SELECT b.component, b.currency, b.amount, b.amount_state, "
    "b.sign_convention FROM balances b "
    "WHERE b.owner_id = %s AND b.snapshot_id = %s "
    "AND (b.component, b.currency) > (%s, %s) "
    "ORDER BY b.component, b.currency LIMIT %s",
    "activities_watermark": "SELECT COUNT(*) AS n, COALESCE(BIT_XOR(CONV(LEFT("
    "SHA2(CONCAT(a.id, ':', r.id), 256), 15), 16, 10)), 0) AS x "
    "FROM activities a JOIN activity_revisions r "
    "ON r.owner_id = %s AND r.owner_id = a.owner_id "
    "AND r.id = a.effective_revision_id AND r.activity_id = a.id "
    "WHERE a.owner_id = %s AND a.account_id = %s AND a.status = 'effective'",
    "activities": "SELECT a.id, a.activity_class, a.trade_date, a.trade_at, "
    "a.time_precision, a.settle_date, a.instrument_id, r.revision_no, "
    f"r.valid_as_of, r.observed_at, r.original_type, {_VSTATE_ACTIVITY}, "
    "r.currency, r.description "
    "FROM activities a JOIN activity_revisions r "
    "ON r.owner_id = %s AND r.owner_id = a.owner_id "
    "AND r.id = a.effective_revision_id AND r.activity_id = a.id "
    "WHERE a.owner_id = %s AND a.account_id = %s AND a.status = 'effective' "
    "AND a.trade_date >= %s AND a.trade_date <= %s "
    "AND (a.trade_date, a.id) > (%s, %s) "
    "ORDER BY a.trade_date, a.id LIMIT %s",
    # #1770: every accepted positions generation (effective or superseded) of
    # the active owner's non-excluded accounts, one row per position row (an
    # empty generation is one row with null position columns). An erased
    # generation was deleted with its snapshot (FS-039), so it has no row here.
    "positions_history": "SELECT g.id AS generation_id, g.account_id, "
    "g.generation_no, s.valid_as_of, s.completeness, p.instrument_id, "
    "p.market_value, p.market_value_state, p.cost_basis_total, "
    "p.cost_basis_total_state, p.currency "
    "FROM canonical_generations g JOIN owners o ON o.owner_id = %s "
    "AND o.id = g.owner_id AND o.status = 'active' "
    "JOIN account_snapshots s ON s.owner_id = %s AND s.owner_id = g.owner_id "
    "AND s.id = g.snapshot_id "
    "JOIN accounts a ON a.owner_id = %s AND a.owner_id = g.owner_id "
    "AND a.id = g.account_id AND a.lifecycle <> 'excluded' "
    "LEFT JOIN position_snapshots p ON p.owner_id = %s "
    "AND p.owner_id = g.owner_id AND p.snapshot_id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.resource = 'positions' "
    "AND (g.effective_marker = 1 OR g.superseded_at IS NOT NULL) "
    "ORDER BY g.id, p.instrument_id, p.position_discriminator",
    # #1659: the positions chains' in-force intervals (ids, numbers, instants);
    # an erased generation's interval keeps its number with no generation id.
    "positions_intervals": "SELECT i.account_id, i.id, i.generation_id, "
    "i.generation_no, i.in_force_from FROM canonical_generation_intervals i "
    "WHERE i.owner_id = %s AND i.resource = 'positions'",
    # accounts with an effective balances generation (a balances-only account
    # keeps every history point partial); an inactive owner reads nothing
    "balances_effective": "SELECT g.account_id, s.valid_as_of "
    "FROM canonical_generations g JOIN owners o ON o.owner_id = %s "
    "AND o.id = g.owner_id AND o.status = 'active' "
    "JOIN account_snapshots s ON s.owner_id = %s "
    "AND s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "JOIN accounts a ON a.owner_id = %s AND a.owner_id = g.owner_id "
    "AND a.id = g.account_id AND a.lifecycle <> 'excluded' "
    "WHERE g.owner_id = %s AND g.resource = 'balances' AND g.effective_marker = 1",
}

# ---- #1684 (#1653 I2): activities as known at K ------------------------------------
#
# Named placeholders (``%(k)s``) keep the long statements readable; they are
# turned into positional ``%s`` below (:func:`_positional`), so the SQL text the
# owner-predicate test reads is the one executed.
#
# KNOWN(x) (design D3): x's generation has an interval of this owner that
# started at or before K. Interval starts are the knowledge timeline: never
# ``published_at``, ``observed_at`` or ``generation_no`` (reused after a head
# erasure). START(x): the first interval start of x's generation.


def _known(alias: str, rev: str) -> str:
    return (
        f"EXISTS (SELECT 1 FROM canonical_generation_intervals {alias} "
        f"WHERE {alias}.owner_id = %(owner)s AND {alias}.generation_id = "
        f"{rev}.generation_id AND {alias}.in_force_from <= %(k)s)"
    )


def _start(alias: str, rev: str) -> str:
    return (
        f"(SELECT MIN({alias}.in_force_from) FROM canonical_generation_intervals "
        f"{alias} WHERE {alias}.owner_id = %(owner)s AND {alias}.generation_id = "
        f"{rev}.generation_id)"
    )


def _erased_between(alias: str, low: str, high: str) -> str:
    """Return the test: an erased interval of the chain starts in ``[low, high]``."""
    return (
        f"EXISTS (SELECT 1 FROM canonical_generation_intervals {alias} "
        f"WHERE {alias}.owner_id = %(owner)s AND {alias}.account_id = a.account_id "
        f"AND {alias}.resource = %(resource)s AND {alias}.generation_id IS NULL "
        f"AND {alias}.in_force_from >= {low} AND {alias}.in_force_from <= {high})"
    )


# 5.1: c(K), e(K), unplaced generations u, and the pre-#1643 erasure flag p.
# R1: p compares tombstone times with the owner's earliest *written* interval
# on any chain (once #1643 wrote one, later erasures leave erased intervals).
# #1751: a tombstone whose erasure_era is 'intervals' is skipped: the eraser
# proved every generation it deleted kept an erased interval, so p does not
# need a restore interval (none is written when no generation is left).
# Every other tombstone (old rows, 'unproven') keeps the timing rule.
# The reader holds only (owner_id, erased_at, erasure_era) of erasure_tombstones.
_HORIZON = (
    "SELECT (SELECT COUNT(*) FROM canonical_generation_intervals c "
    "WHERE c.owner_id = %(owner)s AND c.account_id = %(account)s "
    "AND c.resource = %(resource)s AND c.in_force_from <= %(k)s) AS intervals, "
    "(SELECT COUNT(*) FROM canonical_generation_intervals e "
    "WHERE e.owner_id = %(owner)s AND e.account_id = %(account)s "
    "AND e.resource = %(resource)s AND e.in_force_from <= %(k)s "
    "AND e.generation_id IS NULL) AS erased, "
    "(SELECT COUNT(*) FROM canonical_generations g "
    "WHERE g.owner_id = %(owner)s AND g.account_id = %(account)s "
    "AND g.resource = %(resource)s AND NOT EXISTS (SELECT 1 FROM "
    "canonical_generation_intervals u WHERE u.owner_id = %(owner)s "
    "AND u.owner_id = g.owner_id AND u.generation_id = g.id)) AS unplaced, "
    "EXISTS (SELECT 1 FROM erasure_tombstones t WHERE t.owner_id = %(owner)s "
    "AND t.erasure_era <> 'intervals' AND NOT EXISTS (SELECT 1 FROM canonical_generation_intervals w "
    "WHERE w.owner_id = %(owner)s AND w.opened_by <> 'backfill' "
    "AND w.in_force_from <= t.erased_at)) AS erased_before"
)
# 5.2: one page at K. r = the newest revision of the activity known at K (D4),
# of a generation of this chain; n = the next surviving revision above r. A
# gap (n > r + 1) means erasure: the activity is omitted when an erased
# interval of the chain starts in [START(r), min(K, START(n))] (the missing
# revision may have been known at K); a gap with no erased interval in
# [START(r), START(n)] at all is returned flagged ``unexplained_gap`` and the
# service refuses the request. ``a.status`` is deliberately not read (3.3).
# A cancelled pick is not returned, except when its gap must fail the request
# (unexplained, or any gap when the pre-#1643 flag p is set, R2): dropping it
# would answer ``hit`` with the activity silently absent (fail-open).
_GAP = "(n.id IS NOT NULL AND n.revision_no > r.revision_no + 1)"


def _unexplained(x: str, sr: str, sn: str) -> str:
    """Return the test: a gap with no erased interval in [START(r), START(n)]."""
    return f"({_GAP} AND NOT {_erased_between(x, _start(sr, 'r'), _start(sn, 'n'))})"


_KNOWN_ACTIVITIES = (
    # A18 (#1685): drive the page from the account's trade-date index. Without the
    # hint MySQL 8.4 starts from the intervals known at K (semi-join LooseScan)
    # and sorts every known revision: ~450 ms instead of ~10 ms per 100-row
    # page on 20k activities x 3 revisions.
    "SELECT /*+ JOIN_PREFIX(a) */ a.id, a.activity_class, a.trade_date, "
    "a.trade_at, a.time_precision, a.settle_date, a.instrument_id, r.revision_no, r.valid_as_of, r.observed_at, "
    f"r.original_type, {_VSTATE_ACTIVITY}, r.currency, r.description, "
    f"l.lifecycle, {_GAP} AS revision_gap, "
    f"{_unexplained('x', 's1', 's2')} AS unexplained_gap "
    "FROM activities a JOIN activity_revisions r "
    "ON r.owner_id = %(owner)s AND r.owner_id = a.owner_id AND r.activity_id = a.id "
    "JOIN canonical_generations g "
    "ON g.owner_id = %(owner)s AND g.owner_id = r.owner_id AND g.id = r.generation_id "
    "AND g.account_id = a.account_id AND g.resource = %(resource)s "
    "LEFT JOIN activity_revision_lifecycles l "
    "ON l.owner_id = %(owner)s AND l.owner_id = r.owner_id AND l.revision_id = r.id "
    "LEFT JOIN activity_revisions n "
    "ON n.owner_id = %(owner)s AND n.activity_id = a.id "
    "AND n.revision_no = (SELECT MIN(m.revision_no) FROM activity_revisions m "
    "WHERE m.owner_id = %(owner)s AND m.activity_id = a.id "
    "AND m.revision_no > r.revision_no) "
    "WHERE a.owner_id = %(owner)s AND a.account_id = %(account)s "
    "AND a.trade_date >= %(lo)s AND a.trade_date <= %(hi)s "
    "AND (a.trade_date, a.id) > (%(after_date)s, %(after_id)s) "
    f"AND {_known('k1', 'r')} "
    "AND NOT EXISTS (SELECT 1 FROM activity_revisions q "
    "WHERE q.owner_id = %(owner)s AND q.activity_id = a.id "
    f"AND q.revision_no > r.revision_no AND {_known('k2', 'q')}) "
    f"AND NOT ({_GAP} AND "
    f"{_erased_between('y', _start('s3', 'r'), 'LEAST(%(k)s, ' + _start('s4', 'n') + ')')}) "
    "AND (l.lifecycle IS NULL OR l.lifecycle = 'active' "
    f"OR ({_GAP} AND (%(p)s = 1 OR {_unexplained('z', 's5', 's6')}))) "
    "ORDER BY a.trade_date, a.id LIMIT %(limit)s"
)
_NAMED = re.compile(r"%\((\w+)\)s")


def _positional(sql: str) -> tuple[str, tuple[str, ...]]:
    """Return ``sql`` with ``%(name)s`` turned into ``%s`` and the name order."""
    return _NAMED.sub("%s", sql), tuple(_NAMED.findall(sql))


ARGS: dict[str, tuple[str, ...]] = {}
for _name, _sql in (
    ("activity_horizon", _HORIZON),
    ("activities_known", _KNOWN_ACTIVITIES),
):
    QUERIES[_name], ARGS[_name] = _positional(_sql)

# Keyset floors: every real key sorts after these (ids are ASCII UUIDs).
_MIN_KEY = ""
_MIN_DATE = date(1, 1, 1)
_MAX_DATE = date(9999, 12, 31)
_MAX_INSTANT = datetime(9999, 12, 31, 23, 59, 59)


class SqlSession:
    """Owner-scoped reads on one read-only, consistent-snapshot cursor."""

    def __init__(self, cursor: Any) -> None:
        """Bind the DB-API cursor of the open transaction."""
        self._cur = cursor

    def _named(self, name: str, values: dict[str, Any]) -> list[dict[str, Any]]:
        return self._rows(name, [values[n] for n in ARGS[name]])

    def _rows(self, name: str, args: Sequence[Any]) -> list[dict[str, Any]]:
        self._cur.execute(QUERIES[name], tuple(args))
        cols = [d[0] for d in self._cur.description or ()]
        return [dict(zip(cols, row)) for row in self._cur.fetchall()]

    def accounts(self, owner_id: str, after: str | None, limit: int):
        """Accounts after ``after`` in id order (``limit + 1`` rows)."""
        args = (owner_id, owner_id, after or _MIN_KEY, limit + 1)
        return self._rows("accounts", args)

    def account(self, owner_id: str, account_id: str) -> dict[str, Any] | None:
        """One account of ``owner_id`` (None when unknown or foreign)."""
        rows = self._rows("account", (owner_id, owner_id, account_id))
        return rows[0] if rows else None

    def generation(
        self,
        owner_id: str,
        account_id: str,
        resource: str,
        as_of: datetime | None,
    ) -> dict[str, Any] | None:
        """Return the effective generation, or the one in force at ``as_of``.

        For ``as_of`` the in-force interval decides (#1643). None when no
        generation was in force; a row with ``erased_generation`` true (and no
        ``id``) when the generation in force then was erased since.
        """
        horizon = _MAX_INSTANT if as_of is None else as_of
        base = (owner_id, horizon, owner_id, owner_id, account_id, resource)
        if as_of is None:
            rows = self._rows("generation_effective", base)
        else:
            rows = self._rows(
                "generation_as_of",
                (owner_id, as_of, owner_id, owner_id, owner_id, account_id)
                + (resource, as_of, as_of),
            )
        if not rows:
            return None
        row = rows[0]
        if as_of is not None:
            row["erased_generation"] = bool(row.get("erased_generation"))
        return row

    def positions(self, owner_id, snapshot_id, after, limit):
        """Position rows of one snapshot, keyset by instrument/discriminator."""
        key = after or [_MIN_KEY, _MIN_KEY]
        args = (owner_id, owner_id, snapshot_id, key[0], key[1], limit + 1)
        return self._rows("positions", args)

    def balances(self, owner_id, snapshot_id, after, limit):
        """Balance rows of one snapshot, keyset by component/currency."""
        key = after or [_MIN_KEY, _MIN_KEY]
        return self._rows(
            "balances", (owner_id, snapshot_id, key[0], key[1], limit + 1)
        )

    def activities_watermark(self, owner_id: str, account_id: str) -> str:
        """Return a digest of the account's effective activity revision set."""
        row = self._rows("activities_watermark", (owner_id, owner_id, account_id))[0]
        return f"{int(row['n'])}.{int(row['x'])}"

    def activities(
        self,
        owner_id: str,
        account_id: str,
        start: date | None,
        end: date | None,
        after: list[str] | None,
        limit: int,
    ):
        """Effective activities (effective revision), keyset by date/id."""
        key = after or [_MIN_DATE.isoformat(), _MIN_KEY]
        args = (
            owner_id,
            owner_id,
            account_id,
            start or _MIN_DATE,
            end or _MAX_DATE,
            key[0],
            key[1],
            limit + 1,
        )
        return self._rows("activities", args)

    def positions_history(self, owner_id: str) -> list[dict[str, Any]]:
        """Rows of every accepted positions generation of the owner (#1770)."""
        return self._rows("positions_history", (owner_id,) * 5)

    def positions_intervals(self, owner_id: str) -> list[tuple]:
        """``(account_id, id, generation_id, generation_no, in_force_from)``."""
        return [
            (r["account_id"], r["id"], r["generation_id"])
            + (r["generation_no"], r["in_force_from"])
            for r in self._rows("positions_intervals", (owner_id,))
        ]

    def balances_effective(self, owner_id: str) -> list[dict[str, Any]]:
        """Account id and ``valid_as_of`` of each effective balances generation."""
        return self._rows("balances_effective", (owner_id,) * 4)

    def activity_horizon(
        self, owner_id: str, account_id: str, k: datetime
    ) -> dict[str, Any]:
        """``c(K)``, ``e(K)``, unplaced generations and the flag ``p`` (5.1)."""
        values = {
            "owner": owner_id,
            "account": account_id,
            "resource": "activities",
            "k": k,
        }
        return self._named("activity_horizon", values)[0]

    def activities_known(  # pylint: disable=too-many-arguments
        self,
        owner_id: str,
        account_id: str,
        k: datetime,
        start: date | None,
        end: date | None,
        after: list[str] | None,
        limit: int,
        *,
        flagged: bool,
    ):
        """Activities at their revision known at ``k``, keyset by date/id (5.2).

        ``flagged`` is the pre-#1643 erasure flag ``p`` of 5.1: with it, a
        cancelled pick with any revision gap is returned so the service can
        refuse it (R2).
        """
        key = after or [_MIN_DATE.isoformat(), _MIN_KEY]
        values = {
            "owner": owner_id,
            "account": account_id,
            "resource": "activities",
            "k": k,
            "lo": start or _MIN_DATE,
            "hi": end or _MAX_DATE,
            "after_date": key[0],
            "after_id": key[1],
            "limit": limit + 1,
            "p": int(flagged),
        }
        return self._named("activities_known", values)


def _quiet(action: Callable[[], Any]) -> None:
    try:
        action()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("reader connection cleanup failed")


class PortfolioReadRepository:
    """Opens one read-only snapshot session per request."""

    def __init__(
        self,
        connect: Callable[[], Any],
        database: str,
        *,
        session_factory: Callable[[Any], Any] = SqlSession,
    ) -> None:
        """``connect`` returns a new DB-API connection to ``database``.

        ``session_factory`` wraps the open read-only cursor; the status summary
        (#1690) passes its own aggregate session and shares this transaction
        handling.
        """
        self._connect = connect
        self._database = database
        self._session_factory = session_factory

    @contextmanager
    def session(self) -> Iterator[Any]:
        """Yield a :class:`SqlSession`; any store failure is ``Unavailable``."""
        try:
            conn = self._connect()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            logger.warning("portfolio reader connect failed (%s)", type(exc).__name__)
            raise Unavailable() from None
        try:
            cur = conn.cursor()
            cur.execute("SELECT DATABASE()")
            row = cur.fetchone()
            if not row or row[0] != self._database:
                logger.warning("portfolio reader connected to an unexpected schema")
                raise Unavailable()
            # The consistent snapshot only holds under REPEATABLE READ.
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            yield self._session_factory(cur)
        except ReadApiError:
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            logger.warning("portfolio reader query failed (%s)", type(exc).__name__)
            raise Unavailable() from None
        finally:
            _quiet(conn.rollback)
            _quiet(conn.close)
