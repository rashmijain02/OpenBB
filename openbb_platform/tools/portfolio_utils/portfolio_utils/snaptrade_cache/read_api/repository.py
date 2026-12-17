"""SQL reads of the restricted mirror API (#1561, FS-020).

Metadata tables only: ``source_capabilities``, ``source_fetch_coverage``,
``source_sync_runs`` and ``source_snapshot_batches``. No statement names a
payload, typed financial or account table, and every table alias is filtered
on ``binding_id = %s`` (the mirror has no ``owner_id``; the binding is the
owner's scope, data-model section 2). Each request runs in one read-only
consistent-snapshot transaction that is rolled back and closed afterwards.

Driver and connection failures become :class:`Unavailable` with no driver
text (hosts, SQL and values never reach the error or the log).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from ...portfolio_db.read_api.errors import ReadApiError, Unavailable

# Statements are module constants; every value is a %s parameter.
# ruff: noqa: S608

logger = logging.getLogger(__name__)

UNAVAILABLE_MESSAGE = "source mirror unavailable; retry later"

_CAPABILITY_COLUMNS = (
    "c.id, c.binding_id, c.remote_account_id, c.resource, c.observed_revision, "
    "c.support_state, c.supported_fields, c.history_limit_days, c.evidence_kind, "
    "c.evidence_at"
)
_COVERAGE_COLUMNS = (
    "v.id, v.binding_id, v.remote_account_id, v.resource, v.window_start, "
    "v.window_end, v.returned_start, v.returned_end, v.batch_id, v.state, "
    "v.complete_through, v.page_count, v.initial_sync_state, v.sync_run_id, "
    "v.error_class, v.recorded_at"
)
_RUN_COLUMNS = (
    "r.id, r.requested_by, r.state, r.attempts, r.policy_epoch, r.counters, "
    "r.error_class, r.queued_at, r.started_at, r.heartbeat_at, r.finished_at"
)

QUERIES: dict[str, str] = {
    # latest observed revision per (account, resource) of the binding
    "capabilities": f"SELECT {_CAPABILITY_COLUMNS} FROM source_capabilities c "
    "LEFT JOIN source_capabilities n ON n.binding_id = %s "
    "AND n.binding_id = c.binding_id AND n.remote_account_id = c.remote_account_id "
    "AND n.resource = c.resource AND n.observed_revision > c.observed_revision "
    "WHERE c.binding_id = %s AND n.id IS NULL AND c.id > %s "
    "ORDER BY c.id LIMIT %s",
    "coverage": f"SELECT {_COVERAGE_COLUMNS} FROM source_fetch_coverage v "
    "WHERE v.binding_id = %s AND v.id < %s ORDER BY v.id DESC LIMIT %s",
    "coverage_resource": f"SELECT {_COVERAGE_COLUMNS} FROM source_fetch_coverage v "
    "WHERE v.binding_id = %s AND v.resource = %s AND v.id < %s "
    "ORDER BY v.id DESC LIMIT %s",
    "sync_runs": f"SELECT {_RUN_COLUMNS} FROM source_sync_runs r "
    "WHERE r.binding_id = %s AND (r.queued_at, r.id) < (%s, %s) "
    "ORDER BY r.queued_at DESC, r.id DESC LIMIT %s",
    "sync_state_counts": "SELECT r.state, COUNT(*) AS n FROM source_sync_runs r "
    "WHERE r.binding_id = %s GROUP BY r.state",
    "sync_last_success": "SELECT MAX(r.finished_at) AS last_success_at "
    "FROM source_sync_runs r WHERE r.binding_id = %s AND r.state = 'complete'",
    "receipt": "SELECT b.id, b.binding_id, b.remote_account_id, b.resource, "
    "b.sync_run_id, b.source_as_of, b.retrieved_at, b.completion_state, "
    "b.page_count, b.row_count, b.schema_version, b.adapter_version, "
    "b.committed_at, (b.payload_set_hmac IS NOT NULL) AS has_payload_set "
    "FROM source_snapshot_batches b WHERE b.binding_id = %s AND b.id = %s",
}

# Keyset ceilings/floors: every real key sorts inside these.
_MAX_ROWID = 18446744073709551615  # BIGINT UNSIGNED max
_MAX_TS = datetime(9999, 12, 31, 23, 59, 59)
_MAX_ID = "~"  # sorts after every ASCII UUID


class MirrorSession:
    """Binding-scoped reads on one read-only, consistent-snapshot cursor."""

    def __init__(self, cursor: Any) -> None:
        """Bind the DB-API cursor of the open transaction."""
        self._cur = cursor

    def _rows(self, name: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        self._cur.execute(QUERIES[name], args)
        cols = [d[0] for d in self._cur.description or ()]
        return [dict(zip(cols, row)) for row in self._cur.fetchall()]

    def capabilities(self, binding_id: str, after: int | None, limit: int):
        """Latest capability observations, keyset by row id (``limit + 1``)."""
        return self._rows(
            "capabilities", (binding_id, binding_id, after or 0, limit + 1)
        )

    def coverage(
        self, binding_id: str, resource: str | None, before: int | None, limit: int
    ):
        """Coverage records newest first, keyset by row id (``limit + 1``)."""
        ceiling = _MAX_ROWID if before is None else before
        if resource is None:
            return self._rows("coverage", (binding_id, ceiling, limit + 1))
        return self._rows(
            "coverage_resource", (binding_id, resource, ceiling, limit + 1)
        )

    def sync_runs(
        self, binding_id: str, before: tuple[datetime, str] | None, limit: int
    ):
        """Sync runs newest first, keyset by (queued_at, id)."""
        at, rid = before or (_MAX_TS, _MAX_ID)
        return self._rows("sync_runs", (binding_id, at, rid, limit + 1))

    def sync_summary(self, binding_id: str) -> dict[str, Any]:
        """Per-state run counts and the last successful finish time."""
        counts = {
            r["state"]: int(r["n"])
            for r in self._rows("sync_state_counts", (binding_id,))
        }
        last = self._rows("sync_last_success", (binding_id,))
        return {
            "state_counts": counts,
            "last_success_at": last[0]["last_success_at"] if last else None,
        }

    def receipt(self, binding_id: str, receipt_id: str) -> dict[str, Any] | None:
        """One batch receipt of the binding (None when unknown or foreign)."""
        rows = self._rows("receipt", (binding_id, receipt_id))
        return rows[0] if rows else None


def _quiet(action: Callable[[], Any]) -> None:
    try:
        action()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("mirror reader connection cleanup failed")


class MirrorReadRepository:
    """Opens one read-only snapshot session per request."""

    def __init__(self, connect: Callable[[], Any], database: str) -> None:
        """``connect`` returns a new DB-API connection to ``database``."""
        self._connect = connect
        self._database = database

    @contextmanager
    def session(self) -> Iterator[MirrorSession]:
        """Yield a :class:`MirrorSession`; any store failure is ``Unavailable``."""
        try:
            conn = self._connect()
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            logger.warning("mirror reader connect failed (%s)", type(exc).__name__)
            raise Unavailable(UNAVAILABLE_MESSAGE) from None
        try:
            cur = conn.cursor()
            cur.execute("SELECT DATABASE()")
            row = cur.fetchone()
            if not row or row[0] != self._database:
                logger.warning("mirror reader connected to an unexpected schema")
                raise Unavailable(UNAVAILABLE_MESSAGE)
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            yield MirrorSession(cur)
        except ReadApiError:
            raise
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            logger.warning("mirror reader query failed (%s)", type(exc).__name__)
            raise Unavailable(UNAVAILABLE_MESSAGE) from None
        finally:
            _quiet(conn.rollback)
            _quiet(conn.close)
