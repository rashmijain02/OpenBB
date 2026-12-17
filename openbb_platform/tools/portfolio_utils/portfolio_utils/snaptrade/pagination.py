"""Pagination completeness and snapshot reads (FS-008, #1548, PRD 14).

:func:`fetch_transactions` walks ``GET /accounts/{accountId}/transactions``
(``data`` + ``pagination{offset, limit, total}``) to completion and returns a
:class:`~portfolio_utils.snaptrade.envelope.ReadEnvelope`. A partial page set
is never reported complete. Each of these stops paging and yields an
``incomplete`` envelope with a reason:

``missing_page``       the server answered a later offset than requested
``cursor_loop``        the server answered an offset already seen / earlier
``total_mismatch``     ``total`` changed between pages, or rows != total
``page_size_anomaly``  more rows than the limit, a short or empty page
                       before ``total``, or a limit above the one requested
``malformed_page``     not the ``data``/``pagination`` shape, or bad ints
``max_pages_exceeded`` the ``max_pages`` bound was reached first
``fetch_failed``       a page could not be read after bounded retries

A server that caps the page size below the requested ``limit`` (and says so
in ``pagination.limit``) is followed, not flagged. Cost-guard and other
``OperationDenied`` vetoes propagate: they are policy, not data gaps.

:func:`fetch_snapshot` reads a single-response resource (positions,
balances) into an envelope with its ``data_freshness.as_of``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from .envelope import (
    DEFAULT_MAX_AGE_SECONDS,
    Coverage,
    Freshness,
    IncompleteReason,
    ReadEnvelope,
    assess_freshness,
    completeness_for,
    resource_key,
)
from .errors import OperationDenied, SnapTradeAdapterError
from .ratelimit import RateLimitState
from .retry import ReadAttempt

logger = logging.getLogger("portfolio_utils.snaptrade")

__all__ = ["MAX_PAGES_CAP", "fetch_snapshot", "fetch_transactions"]

#: Hard upper bound on ``max_pages`` (1000 pages x 1000 rows).
MAX_PAGES_CAP = 1000
_PAGED_OPS = frozenset({"get_transactions", "get_activities"})
_R = IncompleteReason


class Reader(Protocol):
    """What the fetchers need from :class:`~.retry.ResilientReader`."""

    @property
    def rate_limit(self) -> RateLimitState:
        """Return the current rate-limit snapshot."""

    def now(self) -> float:
        """Return the wall-clock time."""

    def read(
        self,
        op_id: str,
        path_params: Mapping[str, Any] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> ReadAttempt:
        """Run one read with retries."""


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _parse_page(data: Any) -> tuple[list[Any], int, int, int] | None:
    if not isinstance(data, dict):
        return None
    rows = data.get("data")
    pagination = data.get("pagination")
    if not isinstance(rows, list) or not isinstance(pagination, dict):
        return None
    offset = _int(pagination.get("offset"))
    limit = _int(pagination.get("limit"))
    total = _int(pagination.get("total"))
    if offset is None or limit is None or total is None:
        return None
    return rows, offset, limit, total


def _check_page(  # pylint: disable=too-many-arguments,too-many-return-statements
    *,
    requested_offset: int,
    requested_limit: int,
    seen: set[int],
    total: int | None,
    page: tuple[list[Any], int, int, int],
) -> IncompleteReason | None:
    rows, offset, limit, page_total = page
    if offset != requested_offset:
        if offset in seen or offset < requested_offset:
            return _R.CURSOR_LOOP
        return _R.MISSING_PAGE
    if total is not None and page_total != total:
        return _R.TOTAL_MISMATCH
    if limit < 1 or limit > requested_limit or len(rows) > limit:
        return _R.PAGE_SIZE_ANOMALY
    expected = min(limit, max(page_total - offset, 0))
    if len(rows) != expected:
        return _R.PAGE_SIZE_ANOMALY
    return None


def _validated_bounds(page_size: int, max_pages: int) -> None:
    for value, high, name in (
        (page_size, 1000, "page_size"),
        (max_pages, MAX_PAGES_CAP, "max_pages"),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        if not 1 <= value <= high:
            raise ValueError(f"{name} is out of range")


def fetch_transactions(  # pylint: disable=too-many-arguments,too-many-locals
    reader: Reader,
    account_id: str,
    *,
    connection_is_disabled: bool | None = None,
    start_date: Any = None,
    end_date: Any = None,
    transaction_type: str | None = None,
    page_size: int = 100,
    max_pages: int = 100,
    op_id: str = "get_transactions",
) -> ReadEnvelope:
    """Read every transaction page for one account into an envelope."""
    _validated_bounds(page_size, max_pages)
    if op_id not in _PAGED_OPS:
        raise ValueError("operation is not a paged transaction read")
    base_query = {
        k: v
        for k, v in (
            ("startDate", start_date),
            ("endDate", end_date),
            ("type", transaction_type),
        )
        if v is not None
    }
    key = resource_key(op_id, account_id)
    records: list[Any] = []
    seen: set[int] = set()
    reasons: list[IncompleteReason] = []
    total: int | None = None
    pages = attempts = 0
    offset = 0
    limit = page_size
    error_category: str | None = None
    while True:
        if pages >= max_pages:
            reasons.append(_R.MAX_PAGES_EXCEEDED)
            break
        query = {**base_query, "offset": offset, "limit": limit}
        try:
            attempt = reader.read(op_id, {"accountId": account_id}, query)
        except OperationDenied:
            raise
        except SnapTradeAdapterError as exc:
            reasons.append(_R.FETCH_FAILED)
            error_category = getattr(exc, "last_category", None) or exc.category
            break
        attempts += attempt.attempts
        pages += 1
        page = _parse_page(attempt.result.data)
        if page is None:
            reasons.append(_R.MALFORMED_PAGE)
            break
        problem = _check_page(
            requested_offset=offset,
            requested_limit=limit,
            seen=seen,
            total=total,
            page=page,
        )
        if problem is not None:
            reasons.append(problem)
            break
        rows, _, page_limit, page_total = page
        seen.add(offset)
        total = page_total
        limit = page_limit  # follow a server-side cap
        records.extend(rows)
        offset += len(rows)
        if offset >= total:
            break
    if not reasons and len(records) != total:
        reasons.append(_R.TOTAL_MISMATCH)
    return _finish(
        reader,
        op_id=op_id,
        key=key,
        data=records,
        reasons=reasons,
        # Transactions carry no source timestamp in this spec: freshness
        # comes from the connection state alone (never "fresh").
        freshness=assess_freshness(
            connection_is_disabled=connection_is_disabled,
            data_as_of=None,
            now=reader.now(),
        ),
        data_as_of=None,
        pages=pages,
        records=len(records),
        expected_total=total,
        attempts=attempts,
        error_category=error_category,
    )


_SNAPSHOT_SHAPES: Mapping[str, Callable[[Any], bool]] = {
    "get_positions": lambda d: isinstance(d, dict)
    and isinstance(d.get("results"), list),
    "get_balances": lambda d: isinstance(d, dict) and "account_id" in d,
}


def fetch_snapshot(
    reader: Reader,
    op_id: str,
    account_id: str,
    *,
    connection_is_disabled: bool | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> ReadEnvelope:
    """Read one positions/balances snapshot into an envelope."""
    shape_ok = _SNAPSHOT_SHAPES.get(op_id)
    if shape_ok is None:
        raise ValueError("operation is not a snapshot read")
    key = resource_key(op_id, account_id)
    reasons: list[IncompleteReason] = []
    data: Any = None
    attempts = pages = 0
    error_category: str | None = None
    try:
        attempt = reader.read(op_id, {"accountId": account_id})
    except OperationDenied:
        raise
    except SnapTradeAdapterError as exc:
        reasons.append(_R.FETCH_FAILED)
        error_category = getattr(exc, "last_category", None) or exc.category
    else:
        attempts, pages = attempt.attempts, 1
        data = attempt.result.data
        if not shape_ok(data):
            reasons.append(_R.MALFORMED_PAGE)
    as_of = None
    if isinstance(data, dict) and isinstance(data.get("data_freshness"), dict):
        value = data["data_freshness"].get("as_of")
        as_of = value if isinstance(value, str) else None
    freshness = assess_freshness(
        connection_is_disabled=connection_is_disabled,
        data_as_of=as_of,
        now=reader.now(),
        max_age_seconds=max_age_seconds,
    )
    return _finish(
        reader,
        op_id=op_id,
        key=key,
        data=data,
        reasons=reasons,
        freshness=freshness,
        data_as_of=as_of,
        pages=pages,
        records=None,
        expected_total=None,
        attempts=attempts,
        error_category=error_category,
    )


def _finish(  # pylint: disable=too-many-arguments
    reader: Reader,
    *,
    op_id: str,
    key: str,
    data: Any,
    reasons: list[IncompleteReason],
    freshness: Freshness,
    data_as_of: str | None,
    pages: int,
    records: int | None,
    expected_total: int | None,
    attempts: int,
    error_category: str | None,
) -> ReadEnvelope:
    failed = bool(reasons)
    envelope = ReadEnvelope(
        op_id=op_id,
        data=data,
        completeness=completeness_for(reasons),
        reasons=tuple(reasons),
        coverage=Coverage(
            requested=(key,),
            fetched=() if failed else (key,),
            failed=(key,) if failed else (),
        ),
        freshness=freshness,
        data_as_of=data_as_of,
        pages=pages,
        records=records,
        expected_total=expected_total,
        attempts=attempts,
        rate_limit=reader.rate_limit,
        error_category=error_category,
    )
    log = logger.warning if failed else logger.info
    log(
        "snaptrade op=%s completeness=%s reasons=%s pages=%d records=%s "
        "expected=%s freshness=%s",
        op_id,
        envelope.completeness.value,
        ",".join(r.value for r in envelope.reasons) or "-",
        pages,
        records,
        expected_total,
        freshness.value,
    )
    return envelope
