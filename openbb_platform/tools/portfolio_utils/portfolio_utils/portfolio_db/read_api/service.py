"""Canonical read service (#1560, FS-019; PRD 13.6, spec US4).

DB-only: it reads ``openbb_portfolio`` through a repository session and never
calls a broker, the SnapTrade adapter or any network service, on a miss, a
stale generation, an outage or an unknown resource alike.

``cache_state`` of a resource read:

* ``unsupported``: the account kind cannot have the resource (a deposit
  account has no positions), or the resource is capability-gated (orders, D6);
* ``miss``: a known account with no published generation, so ``data`` is null
  and coverage is null (never "0 holdings");
* ``verified-empty``: a published complete-empty generation, ``data`` is ``[]``
  with its completeness evidence;
* ``stale``: a published generation older than the threshold (served, with a
  warning; never refreshed inline);
* ``hit``: a fresh published generation;
* ``unavailable``: the store cannot be read (raised as ``Unavailable``).

As-of reads (``as_of``, positions and balances) return the generation that was
in force at that instant according to the recorded in-force intervals (#1643),
so a generation made effective again by an owner rollback or an erasure
restore never answers for a period when another one was in force. When the
generation in force at ``as_of`` was erased since (FS-039), the answer is
``miss`` (``data`` and coverage null) with the warning ``generation_erased``:
erased data is not served and no other generation stands in for it. An instant
before the chain's first recorded interval is a plain ``miss``.

Pagination is generation bound: a cursor carries the generation id it was cut
from, and a later page whose generation in force differs is refused with
``generation_changed`` instead of mixing two generations.

Activity history (#1684, ``specs/gh-1653-activity-asof/design.md``): with
``as_known_at=K`` the read returns every activity at the revision known at K
(an interval of its generation started at or before K; generation numbers and
``published_at`` play no part), without cancelled ones. ``as_of=T`` means the
business (trade) date: alone it reads ``trade_date <= D(T)`` (``D(T)`` is the
calendar date of T in the caller's offset) as known at T; with
``as_known_at`` the two cuts are independent. A future cut is refused; a cut
within :data:`settings.SETTLE_HORIZON` of the reader's clock is answered with
``as_known_at_unsettled``. K inside an erased period is ``miss`` with
``generation_erased``; erased history before K adds
``erased_revisions_omitted`` and rules out ``verified-empty``. History that
cannot prove the answer (a generation without an interval, a revision without
a recorded lifecycle, an unexplained revision gap) is ``history_unavailable``
for the whole request. ``as_known_at`` on positions and balances is refused.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ... import ai_privacy
from .. import freshness
from . import codec
from .errors import (
    GenerationChanged,
    HistoryUnavailable,
    InvalidCursor,
    InvalidRequest,
    NotFound,
    Unavailable,
)
from .history import (
    day as _market_day,
    series as _history_series,
)
from .settings import SETTLE_HORIZON

DEFAULT_LIMIT = 100
LOG = logging.getLogger(__name__)
MAX_LIMIT = 500
# PRD 16 / #1691: the shared freshness rule (warn >= 36 h, escalate >= 72 h).
DEFAULT_STALE_AFTER = freshness.WARN_AFTER
DEFAULT_ESCALATE_AFTER = freshness.ESCALATE_AFTER
PRIVATE_SOURCE = "openbb_portfolio"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ALL_KINDS = frozenset(
    {
        "investment",
        "deposit",
        "credit",
        "line_of_credit",
        "annuity",
        "mortgage",
        "other",
    }
)
# Resource -> account kinds that can carry it (PRD 13.5: kind-specific).
SUPPORTED_KINDS: dict[str, frozenset[str]] = {
    "positions": frozenset({"investment", "annuity", "other"}),
    "balances": _ALL_KINDS,
    "activities": _ALL_KINDS,
    "orders": frozenset(),  # D6: deferred, capability-gated
}
_ERASED_WARNING = {
    "code": "generation_erased",
    "message": "the generation in force at as_of was erased; no data is served",
}
_OMITTED_WARNING = {
    "code": "erased_revisions_omitted",
    "message": "revisions published by as_known_at were erased since; they are "
    "not served",
}
_UNSETTLED_WARNING = {
    "code": "as_known_at_unsettled",
    "message": "as_known_at is within the settle horizon; a publish committing "
    "now may still add rows to this cut",
}
_SNAPSHOT_RESOURCES = frozenset({"positions", "balances"})
_POSITION_VALUES = (
    "units",
    "price",
    "market_value",
    "cost_basis_total",
    "cost_basis_per_unit",
)
_ACTIVITY_VALUES = (
    "units",
    "price",
    "amount",
    "fee",
    "commission",
    "accrued_interest",
    "fx_rate",
)


def _values(row: dict[str, Any], columns: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in columns:
        out[col], out[f"{col}_state"] = codec.vstate(row[col], row[f"{col}_state"])
    return out


def _account(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "account_kind": row["account_kind"],
        "institution": row["institution"],
        "masked_label": row["masked_label"],
        "base_currency": codec.currency(row["base_currency"]),
        "lifecycle": row["lifecycle"],
    }


def _position(row: dict[str, Any]) -> dict[str, Any]:
    cash = row["cash_equivalent"]
    return {
        "instrument_id": row["instrument_id"],
        "position_discriminator": row["position_discriminator"],
        "row_kind": row["row_kind"],
        "symbol": row["primary_symbol"],
        "instrument_kind": row["instrument_kind"],
        "instrument_description": row["instrument_description"],
        "analytics_support": row["analytics_support"],
        **_values(row, _POSITION_VALUES),
        "currency": codec.currency(row["currency"]),
        "cash_equivalent": None if cash is None else bool(cash),
        "counted_in_cash": row["counted_in_cash"],
        "acquired_date": codec.day(row["acquired_date"]),
        "term": row["term"],
    }


def _balance(row: dict[str, Any]) -> dict[str, Any]:
    amount, state = codec.vstate(row["amount"], row["amount_state"])
    return {
        "component": row["component"],
        "currency": codec.currency(row["currency"]),
        "amount": amount,
        "amount_state": state,
        "sign_convention": row["sign_convention"],
    }


def _activity(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "activity_class": row["activity_class"],
        "trade_date": codec.day(row["trade_date"]),
        "trade_at": codec.instant(row["trade_at"]),
        "time_precision": row["time_precision"],
        "settle_date": codec.day(row["settle_date"]),
        "instrument_id": row["instrument_id"],
        "revision_no": row["revision_no"],
        "valid_as_of": codec.instant(row["valid_as_of"]),
        "observed_at": codec.instant(row["observed_at"]),
        "original_type": row["original_type"],
        **_values(row, _ACTIVITY_VALUES),
        "currency": codec.currency(row["currency"]),
        "description": row["description"],
    }


# resource -> (session method, row encoder, public sort key of an encoded row)
_RESOURCES: dict[str, tuple[str, Callable, Callable]] = {
    "positions": (
        "positions",
        _position,
        lambda r: [r["instrument_id"], r["position_discriminator"]],
    ),
    "balances": ("balances", _balance, lambda r: [r["component"], r["currency"]]),
    "activities": ("activities", _activity, lambda r: [r["trade_date"], r["id"]]),
}


def _generation_meta(gen: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": gen["id"],
        "number": gen["generation_no"],
        "valid_as_of": codec.instant(gen["valid_as_of"]),
        "published_at": codec.instant(gen["published_at"]),
        "superseded_at": codec.instant(gen["superseded_at"]),
        # #1640: an owner rollback put this older generation in force
        "rolled_back": bool(gen.get("newer_published")),
        **(
            {
                "in_force_from": codec.instant(gen["in_force_from"]),
                "in_force_to": codec.instant(gen.get("in_force_to")),
            }
            if gen.get("in_force_from") is not None
            else {}
        ),
    }


def _envelope(
    data: Any,
    cache_state: str | None,
    meta: dict[str, Any],
    pagination: dict[str, Any] | None = None,
    warnings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the PRD 13.6 envelope and stamp it private/no-model (FS-018)."""
    body = {
        "data": data,
        "pagination": pagination,
        "cache_state": cache_state,
        "meta": {**meta, "privacy_classification": ai_privacy.PRIVATE_NO_MODEL},
        "errors": [],
        "warnings": warnings or [],
        ai_privacy.LINEAGE_KEY: [PRIVATE_SOURCE],
    }
    return ai_privacy.label(body, [PRIVATE_SOURCE])


def error_envelope(error: dict[str, Any], cache_state: str | None) -> dict[str, Any]:
    """Envelope for an error response (no data, labelled private/no-model)."""
    body = _envelope(None, cache_state, {})
    body["errors"] = [error]
    return body


class ReadService:
    """Envelope-producing reads over a repository (see module docstring)."""

    def __init__(
        self,
        repository: Any,
        *,
        clock: Callable[[], datetime] | None = None,
        stale_after: timedelta = DEFAULT_STALE_AFTER,
        settle_horizon: timedelta = SETTLE_HORIZON,
        escalate_after: timedelta = DEFAULT_ESCALATE_AFTER,
    ) -> None:
        """``clock`` returns naive UTC now (stored instants are naive UTC)."""
        self._repo = repository
        self._clock = clock or (lambda: datetime.now(timezone.utc).replace(tzinfo=None))
        self._stale_after = stale_after
        self._settle_horizon = settle_horizon
        self._escalate_after = max(escalate_after, stale_after)

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    def _limit(limit: int) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise InvalidRequest("limit must be an integer")
        if not 1 <= limit <= MAX_LIMIT:
            raise InvalidRequest(f"limit must be between 1 and {MAX_LIMIT}")
        return limit

    @staticmethod
    def _known_account(session: Any, owner_id: str, account_id: str) -> dict:
        if not isinstance(account_id, str) or not _UUID.fullmatch(account_id):
            raise NotFound()
        row = session.account(owner_id, account_id)
        if row is None:
            raise NotFound()
        return row

    @staticmethod
    def _cursor(cursor: str | None, scope: str) -> tuple[str | None, list | None]:
        if cursor is None:
            return None, None
        c_scope, gen, after = codec.decode_cursor(cursor)
        if c_scope != scope:
            raise InvalidCursor()
        return gen, after

    def _page(self, rows, limit, encode, key, scope, gen_id):
        more = len(rows) > limit
        data = [encode(r) for r in rows[:limit]]
        nxt = codec.encode_cursor(scope, gen_id, key(data[-1])) if more else None
        return data, {"limit": limit, "next_cursor": nxt, "generation_id": gen_id}

    # -- accounts --------------------------------------------------------------

    def list_accounts(
        self, owner_id: str, *, cursor: str | None = None, limit: int = DEFAULT_LIMIT
    ) -> dict[str, Any]:
        """List the owner's non-excluded accounts in id order."""
        limit = self._limit(limit)
        _gen, after = self._cursor(cursor, "accounts")
        if after is not None and len(after) != 1:
            raise InvalidCursor()
        with self._repo.session() as s:
            rows = s.accounts(owner_id, after[0] if after else None, limit)
            data, page = self._page(
                rows, limit, _account, lambda r: [r["id"]], "accounts", None
            )
            return _envelope(data, "hit", {"resource": "accounts"}, page)

    def get_account(self, owner_id: str, account_id: str) -> dict[str, Any]:
        """One account (unknown and foreign ids are the same ``not found``)."""
        with self._repo.session() as s:
            row = self._known_account(s, owner_id, account_id)
            return _envelope(_account(row), "hit", {"resource": "account"})

    # -- positions history (#1770) ---------------------------------------------

    def positions_history(self, owner_id: str) -> dict[str, Any]:
        """Return the owner's canonical positions-history series (see ``history``).

        ``data`` is null and ``cache_state`` ``miss`` when no point exists;
        ``partial`` when any point is not ``hit``.
        """
        today = _market_day(self._clock())
        with self._repo.session() as s:
            rows = s.positions_history(owner_id)
            intervals = s.positions_intervals(owner_id)
            balances = [
                r["account_id"]
                for r in s.balances_effective(owner_id)
                if _market_day(r["valid_as_of"]) <= today
            ]
        points, lineage = _history_series(rows, intervals, balances)
        meta = {"resource": "positions_history", "source": PRIVATE_SOURCE, **lineage}
        if not points:
            if rows:
                LOG.warning(
                    "positions history: 0 points from %d generation row(s)", len(rows)
                )
            return _envelope(None, "miss", meta)
        state = "hit" if all(p["cache_state"] == "hit" for p in points) else "partial"
        return _envelope(points, state, meta)

    # -- account resources -----------------------------------------------------

    def read_resource(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        owner_id: str,
        account_id: str,
        resource: str,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
        as_of: datetime | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        as_known_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Read one resource of one account from its published generation."""
        limit = self._limit(limit)
        as_of_db = self._as_of(as_of)
        known_db = self._as_of(as_known_at, "as_known_at")
        if resource not in SUPPORTED_KINDS:
            raise NotFound()
        if resource != "activities" and as_known_at is not None:
            # Q3: snapshot as_of is already a knowledge cut (#1643)
            raise InvalidRequest("as_known_at applies to activities only")
        if resource != "activities" and (start_date or end_date):
            raise InvalidRequest("start_date/end_date apply to activities only")
        if start_date and end_date and start_date > end_date:
            raise InvalidRequest("start_date is after end_date")
        history = resource == "activities" and (as_of or as_known_at) is not None
        # D(T): the business date of as_of in the offset the caller supplied
        business = as_of.date() if history and as_of is not None else None
        if history:
            self._refuse_future(as_of_db, known_db)
        scope = "|".join(
            [
                resource,
                account_id,
                codec.instant(as_of_db) or "",
                codec.day(business) or "",
                codec.instant(known_db) or "",
                codec.day(start_date) or "",
                codec.day(end_date) or "",
            ]
        )
        meta: dict[str, Any] = {
            "resource": resource,
            "account_id": account_id,
            "as_of": codec.instant(as_of_db),
            "source": None,
            "generation": None,
            "source_as_of": None,
            "retrieved_at": None,
            "published_at": None,
            "coverage": None,
            "freshness": None,  # shared class; null for as-of (historical) reads
        }
        with self._repo.session() as s:
            account = self._known_account(s, owner_id, account_id)
            pinned, after = self._cursor(cursor, scope)
            if account["account_kind"] not in SUPPORTED_KINDS[resource]:
                return _envelope(None, "unsupported", meta)
            if history:
                meta.update(
                    as_known_at=codec.instant(known_db or as_of_db),
                    business_date=codec.day(business),
                )
                hi = (
                    end_date
                    if business is None
                    else min(end_date or business, business)
                )
                return self._read_known(
                    s,
                    (owner_id, account_id),
                    known_db or as_of_db,
                    (start_date, hi, business is not None),
                    (pinned, after, limit, scope),
                    meta,
                )
            gen = s.generation(owner_id, account_id, resource, as_of_db)
            if gen is not None and gen.get("erased_generation"):
                # #1643: the generation in force then was erased (FS-039)
                if after is not None:
                    raise GenerationChanged()
                return _envelope(None, "miss", meta, warnings=[dict(_ERASED_WARNING)])
            if gen is not None and resource == "activities":
                # Activities have no immutable snapshot: pin the generation
                # AND the effective revision set, so a correction published
                # without a new generation still refuses the next page.
                mark = s.activities_watermark(owner_id, account_id)
                gen = {**gen, "pin": f"{gen['id']}:{mark}"}
            if after is not None and (
                gen is None or gen.get("pin", gen["id"]) != pinned
            ):
                raise GenerationChanged()
            if gen is None:
                return _envelope(None, "miss", meta)
            window = (start_date, end_date)
            return self._read_generation(
                s,
                (owner_id, account_id, resource),
                gen,
                (after, limit, scope),
                window,
                meta,
            )

    def _as_of(self, as_of: datetime | None, name: str = "as_of") -> datetime | None:
        if as_of is None:
            return None
        try:
            return codec.to_utc_naive(as_of)
        except (ValueError, OverflowError):
            raise InvalidRequest(
                f"{name} must be a timezone-qualified, representable instant"
            ) from None

    def _refuse_future(self, as_of: datetime | None, known: datetime | None) -> None:
        """Q8: a cut later than the reader's clock is not reproducible."""
        now = self._clock()
        if known is not None and known > now:
            raise InvalidRequest("as_known_at is in the future")
        if as_of is not None and as_of > now:
            raise InvalidRequest("as_of is in the future for activities")

    def _read_known(  # pylint: disable=too-many-arguments,too-many-locals
        self, s, target, k, window, paging, meta
    ) -> dict[str, Any]:
        """Activities at their revision known at ``k`` (#1653 3.2, 5.1, 5.2)."""
        owner_id, account_id = target
        lo, hi, business_cut = window
        pinned, after, limit, scope = paging
        if after is not None and len(after) != 2:
            raise InvalidCursor()
        unsettled = k > self._clock() - self._settle_horizon
        gen = s.generation(owner_id, account_id, "activities", k)
        if gen is None or gen.get("erased_generation"):
            if after is not None:
                raise GenerationChanged()
            warnings = [dict(_ERASED_WARNING)] if gen is not None else []
            if unsettled:  # a later interval may still start at or before K
                warnings.append(dict(_UNSETTLED_WARNING))
            return _envelope(None, "miss", meta, warnings=warnings)
        horizon = s.activity_horizon(owner_id, account_id, k)
        if int(horizon["unplaced"]):
            raise HistoryUnavailable()  # D3 invariant: a generation never placed
        erased, flagged = int(horizon["erased"]), bool(int(horizon["erased_before"]))
        pin = f"k:{gen['id']}:{int(horizon['intervals'])}:{erased}:{int(flagged)}"
        if after is not None and pin != pinned:
            raise GenerationChanged()
        rows = s.activities_known(
            owner_id, account_id, k, lo, hi, after, limit, flagged=flagged
        )
        for row in rows[:limit]:
            if (
                # a missing lifecycle, or a cancelled pick the repository kept
                # because its gap must refuse the request
                row["lifecycle"] != "active"
                or row["unexplained_gap"]
                or (flagged and row["revision_gap"])  # R2
            ):
                raise HistoryUnavailable()
        _method, encode, key = _RESOURCES["activities"]
        data, page = self._page(rows, limit, encode, key, scope, pin)
        page["generation_id"] = gen["id"]
        # newer_published is a snapshot rollback signal; it means nothing for
        # activities (clock step back, number reuse; design 3.2)
        meta.update(
            generation=_generation_meta({**gen, "newer_published": 0}),
            published_at=codec.instant(gen["published_at"]),
        )
        empty_proven = (
            after is None
            and not data
            and not business_cut
            and lo is None
            and hi is None
            and not erased
            and not flagged
        )
        warnings: list[dict[str, Any]] = []
        if erased or flagged:
            warnings.append(dict(_OMITTED_WARNING))
        if unsettled:
            warnings.append(dict(_UNSETTLED_WARNING))
        state = "verified-empty" if empty_proven else "hit"
        return _envelope(data, state, meta, page, warnings)

    def _read_generation(  # pylint: disable=too-many-arguments,too-many-locals
        self, s, target, gen, paging, window, meta
    ) -> dict[str, Any]:
        owner_id, account_id, resource = target
        after, limit, scope = paging
        method, encode, key = _RESOURCES[resource]
        expected_key_len = 2
        if after is not None and len(after) != expected_key_len:
            raise InvalidCursor()
        if resource in _SNAPSHOT_RESOURCES:
            if gen["snapshot_id"] is None:
                raise Unavailable()  # integrity: a snapshot generation needs one
            rows = getattr(s, method)(owner_id, gen["snapshot_id"], after, limit)
        else:
            rows = s.activities(owner_id, account_id, *window, after, limit)
        data, page = self._page(
            rows, limit, encode, key, scope, gen.get("pin", gen["id"])
        )
        page["generation_id"] = gen["id"]

        completeness = gen.get("completeness")
        meta.update(
            source=gen.get("source_kind"),
            generation=_generation_meta(gen),
            source_as_of=codec.instant(gen.get("source_as_of") or gen["valid_as_of"]),
            retrieved_at=codec.instant(gen.get("retrieved_at")),
            published_at=codec.instant(gen["published_at"]),
            coverage=(
                {"completeness": completeness, "row_count": gen.get("row_count")}
                if completeness is not None
                else None
            ),
        )
        warnings: list[dict[str, Any]] = []
        if completeness == "complete_empty" or (
            resource == "activities"
            and after is None
            and not data
            and window == (None, None)  # a date window was never proven synced
        ):
            state = "verified-empty"
        else:
            state = "hit"
        if gen.get("newer_published"):
            warnings.append(
                {
                    "code": "rolled_back",
                    "message": "owner rollback: an earlier accepted generation "
                    "is in force",
                }
            )
        if completeness == "partial":
            warnings.append(
                {"code": "incomplete_generation", "message": "generation is partial"}
            )
        elif completeness == "legacy_unverified":
            warnings.append(
                {"code": "legacy_unverified", "message": "legacy import, unverified"}
            )
        reference = self._clock() if meta["as_of"] is None else None
        if reference is not None:
            fresh_at = gen.get("retrieved_at") or gen["published_at"]
            thresholds = {
                "warn_after": self._stale_after,
                "escalate_after": self._escalate_after,
            }
            meta["freshness"] = freshness.classify(fresh_at, reference, **thresholds)
            if freshness.is_stale(meta["freshness"]):
                state = "stale"
            warnings.extend(
                freshness.stale_warnings(
                    meta["freshness"], subject="accepted generation", **thresholds
                )
            )
        return _envelope(data, state, meta, page, warnings)
