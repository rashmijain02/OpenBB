"""Restricted mirror read service (#1561, FS-020; PRD 13.6, 13.7, 15.3).

Read-only, DB-only metadata over ``openbb_snaptrade_cache``: capabilities,
fetch coverage, sync status and snapshot-batch receipts. It never calls a
broker, the SnapTrade adapter or any network service.

What it never returns:

* payloads, ciphertext, payload or content hashes (``pdp_payload_reader`` is a
  separate role and has no route here);
* provider identifiers (remote account ids become an opaque, binding-bound
  ``account_ref``, an HMAC under a server-side key) and the binding id;
* financial values: no balance, position, transaction, order or lot table is
  read, run counters are an allowlist of non-negative integer counts, and
  free-text error classes collapse to ``other``.

Every body is the PRD 13.6 envelope stamped ``private_no_model`` with lineage
``openbb_snaptrade_cache`` and labelled ``acceptance=unaccepted``: source
evidence, not accepted canonical facts (PRD 13.7).
"""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from ... import ai_privacy
from ...portfolio_db import freshness
from ...portfolio_db.read_api import codec
from ...portfolio_db.read_api.errors import InvalidCursor, InvalidRequest, NotFound
from ...portfolio_db.wire_contract import LAST_RETRIEVAL

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
PRIVATE_SOURCE = "openbb_snaptrade_cache"
PROVIDER = "snaptrade"
SENTINEL_DATE = date(1000, 1, 1)  # mirror DDL: "no window" for NOT NULL dates
REF_PREFIX = "acct_"
_REF_DOMAIN = b"openbb-mirror-account-ref:v2:"
MIN_REF_KEY_BYTES = 32
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CLASS = re.compile(r"[a-z][a-z0-9_]{0,39}")
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,63}")
_RESOURCE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_ROWID = re.compile(r"[0-9]{1,20}")
#: Non-financial operational counters a run may report (PRD 15.3 item 5).
COUNTER_KEYS = frozenset(
    {
        "requests",
        "pages",
        "retries",
        "rate_limited",
        "accounts",
        "batches",
        "batches_complete",
        "batches_incomplete",
        "batches_quarantined",
        "errors",
    }
)
MAX_COUNTER = 10**12


@dataclass(frozen=True)
class MirrorScope:
    """The token's owner and that owner's connector binding (D1: one each)."""

    owner_id: str
    binding_id: str
    ref_key: bytes = field(repr=False)


def account_ref(key: bytes, binding_id: str, remote_account_id: str) -> str | None:
    """Opaque, stable handle for a provider account (never the provider id).

    HMAC-SHA-256 under the server-side ref key (``PDP_MIRROR_API_REF_KEY``),
    so a guessed remote id cannot be confirmed without the key. ``None`` for
    connection-level rows (empty remote account id).
    """
    if not remote_account_id:
        return None
    if not isinstance(key, bytes) or len(key) < MIN_REF_KEY_BYTES:
        raise ValueError("account ref key is missing or too short")
    digest = hmac.new(
        key, _REF_DOMAIN + f"{binding_id}:{remote_account_id}".encode(), "sha256"
    ).hexdigest()
    return REF_PREFIX + digest[:24]


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _error_class(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if _CLASS.fullmatch(text) else "other"


def _fields(value: Any) -> list[str]:
    parsed = _json(value)
    if not isinstance(parsed, list):
        return []
    return [f for f in parsed if isinstance(f, str) and _FIELD.fullmatch(f)]


def _counters(value: Any) -> dict[str, int]:
    parsed = _json(value)
    if not isinstance(parsed, dict):
        return {}
    return {
        k: v
        for k, v in parsed.items()
        if k in COUNTER_KEYS
        and isinstance(v, int)
        and not isinstance(v, bool)
        and 0 <= v <= MAX_COUNTER
    }


def _window(value: date | None) -> str | None:
    return None if value is None or value == SENTINEL_DATE else codec.day(value)


def _capability(row: dict[str, Any], key: bytes) -> dict[str, Any]:
    return {
        "account_ref": account_ref(key, row["binding_id"], row["remote_account_id"]),
        "resource": row["resource"],
        "observed_revision": int(row["observed_revision"]),
        "support_state": row["support_state"],
        "supported_fields": _fields(row["supported_fields"]),
        "history_limit_days": row["history_limit_days"],
        "evidence_kind": row["evidence_kind"],
        "evidence_at": codec.instant(row["evidence_at"]),
    }


def _coverage(row: dict[str, Any], key: bytes) -> dict[str, Any]:
    return {
        "account_ref": account_ref(key, row["binding_id"], row["remote_account_id"]),
        "resource": row["resource"],
        "window_start": _window(row["window_start"]),
        "window_end": _window(row["window_end"]),
        "returned_start": codec.day(row["returned_start"]),
        "returned_end": codec.day(row["returned_end"]),
        "state": row["state"],
        "complete_through": codec.day(row["complete_through"]),
        "page_count": int(row["page_count"]),
        "initial_sync_state": row["initial_sync_state"],
        "receipt_id": row["batch_id"],
        "sync_run_id": row["sync_run_id"],
        "error_class": _error_class(row["error_class"]),
        "recorded_at": codec.instant(row["recorded_at"]),
    }


def _run(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "requested_by": row["requested_by"],
        "state": row["state"],
        "attempts": int(row["attempts"]),
        "policy_epoch": int(row["policy_epoch"]),
        "counters": _counters(row["counters"]),
        "error_class": _error_class(row["error_class"]),
        "queued_at": codec.instant(row["queued_at"]),
        "started_at": codec.instant(row["started_at"]),
        "heartbeat_at": codec.instant(row["heartbeat_at"]),
        "finished_at": codec.instant(row["finished_at"]),
    }


def _receipt(row: dict[str, Any], key: bytes) -> dict[str, Any]:
    return {
        "id": row["id"],
        "account_ref": account_ref(key, row["binding_id"], row["remote_account_id"]),
        "resource": row["resource"],
        "sync_run_id": row["sync_run_id"],
        "source_as_of": codec.instant(row["source_as_of"]),
        "retrieved_at": codec.instant(row["retrieved_at"]),
        "completion_state": row["completion_state"],
        "page_count": int(row["page_count"]),
        "row_count": int(row["row_count"]),
        "schema_version": row["schema_version"],
        "adapter_version": row["adapter_version"],
        "committed_at": codec.instant(row["committed_at"]),
        "has_payload_set": bool(row["has_payload_set"]),
    }


def envelope(
    data: Any,
    cache_state: str | None,
    meta: dict[str, Any],
    pagination: dict[str, Any] | None = None,
    warnings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """PRD 13.6 envelope, labelled unaccepted source evidence, private/no-model."""
    body = {
        "data": data,
        "pagination": pagination,
        "cache_state": cache_state,
        "meta": {
            **meta,
            "authority": "source_mirror",
            "acceptance": "unaccepted",
            ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
        },
        "errors": [],
        "warnings": list(warnings or []),
        ai_privacy.LINEAGE_KEY: [PRIVATE_SOURCE],
    }
    return ai_privacy.label(body, [PRIVATE_SOURCE])


def error_envelope(error: dict[str, Any], cache_state: str | None) -> dict[str, Any]:
    """Envelope for an error response (no data, still labelled)."""
    body = envelope(None, cache_state, {})
    body["errors"] = [error]
    return body


class MirrorReadService:
    """Envelope-producing metadata reads over a mirror repository."""

    def __init__(
        self,
        repository: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """``repository.session()`` yields a binding-scoped session.

        ``clock`` returns naive UTC now (stored instants are naive UTC); it
        dates the sync-status freshness class (#1691).
        """
        self._repo = repository
        self._clock = clock or (lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    @staticmethod
    def _limit(limit: Any) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise InvalidRequest("limit must be an integer")
        if not 1 <= limit <= MAX_LIMIT:
            raise InvalidRequest(f"limit must be between 1 and {MAX_LIMIT}")
        return limit

    @staticmethod
    def _after(cursor: str | None, scope: str, size: int) -> list[str] | None:
        if cursor is None:
            return None
        c_scope, _gen, after = codec.decode_cursor(cursor)
        if c_scope != scope or len(after) != size:
            raise InvalidCursor()
        return after

    @staticmethod
    def _rowid(text: str) -> int:
        if not _ROWID.fullmatch(text):
            raise InvalidCursor()
        return int(text)

    @staticmethod
    def _page(rows, limit, encode, key, scope):
        more = len(rows) > limit
        data = [encode(r) for r in rows[:limit]]
        nxt = codec.encode_cursor(scope, None, key(rows[limit - 1])) if more else None
        return data, {"limit": limit, "next_cursor": nxt}

    @staticmethod
    def _state(data: list, first_page: bool) -> str:
        return "miss" if first_page and not data else "hit"

    def capabilities(
        self,
        scope: MirrorScope,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Latest capability observation per account and resource."""
        limit = self._limit(limit)
        after = self._after(cursor, "capabilities", 1)
        start = self._rowid(after[0]) if after else None
        with self._repo.session() as s:
            rows = s.capabilities(scope.binding_id, start, limit)
        data, page = self._page(
            rows,
            limit,
            lambda r: _capability(r, scope.ref_key),
            lambda r: [str(r["id"])],
            "capabilities",
        )
        return envelope(
            data,
            self._state(data, after is None),
            {"resource": "capabilities", "provider": PROVIDER},
            page,
        )

    def coverage(
        self,
        scope: MirrorScope,
        *,
        resource: str | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Fetch-coverage records, newest first, optionally for one resource."""
        limit = self._limit(limit)
        if resource is not None and not _RESOURCE.fullmatch(resource):
            raise InvalidRequest("resource is not a valid resource name")
        cursor_scope = f"coverage|{resource or ''}"
        after = self._after(cursor, cursor_scope, 1)
        before = self._rowid(after[0]) if after else None
        with self._repo.session() as s:
            rows = s.coverage(scope.binding_id, resource, before, limit)
        data, page = self._page(
            rows,
            limit,
            lambda r: _coverage(r, scope.ref_key),
            lambda r: [str(r["id"])],
            cursor_scope,
        )
        return envelope(
            data,
            self._state(data, after is None),
            {"resource": "coverage", "provider": PROVIDER, "filter": resource},
            page,
        )

    def sync_status(
        self,
        scope: MirrorScope,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Sync runs newest first plus a D5-style status summary in ``meta``."""
        limit = self._limit(limit)
        after = self._after(cursor, "sync-status", 2)
        before = None
        if after:
            try:
                at = codec.to_utc_naive(datetime.fromisoformat(after[0]))
            except (ValueError, OverflowError):
                raise InvalidCursor() from None
            if not _UUID.fullmatch(after[1]):
                raise InvalidCursor()
            before = (at, after[1])
        with self._repo.session() as s:
            rows = s.sync_runs(scope.binding_id, before, limit)
            summary = s.sync_summary(scope.binding_id)
        data, page = self._page(
            rows,
            limit,
            _run,
            lambda r: [
                codec.instant(r["queued_at"]).replace("Z", "+00:00"),
                r["id"],
            ],
            "sync-status",
        )
        counts = {
            str(k): int(v)
            for k, v in summary["state_counts"].items()
            if _CLASS.fullmatch(str(k))
        }
        last = summary["last_success_at"]
        if last is not None and last.tzinfo is not None:
            last = codec.to_utc_naive(last)
        state = freshness.classify(last, self._clock())
        meta = {
            "resource": "sync-status",
            "provider": PROVIDER,
            "summary": {
                "provider": PROVIDER,
                "read_only": True,
                "state_counts": counts,
                # #1695: the canonical name; ``last_success_at`` is a
                # deprecated alias kept for one release.
                LAST_RETRIEVAL: codec.instant(summary["last_success_at"]),
                "last_success_at": codec.instant(summary["last_success_at"]),
                "freshness": state,
            },
        }
        return envelope(
            data,
            self._state(data, after is None),
            meta,
            page,
            warnings=freshness.stale_warnings(state, subject="successful sync"),
        )

    def receipt(self, scope: MirrorScope, receipt_id: str) -> dict[str, Any]:
        """One snapshot-batch receipt (unknown, foreign, malformed: not found)."""
        if not isinstance(receipt_id, str) or not _UUID.fullmatch(receipt_id):
            raise NotFound()
        with self._repo.session() as s:
            row = s.receipt(scope.binding_id, receipt_id)
        if row is None:
            raise NotFound()
        return envelope(
            _receipt(row, scope.ref_key),
            "hit",
            {"resource": "receipt", "provider": PROVIDER},
        )
