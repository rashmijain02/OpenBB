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
}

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
