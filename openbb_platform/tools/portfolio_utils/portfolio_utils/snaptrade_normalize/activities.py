"""Pure SnapTrade activity normalizer (FS-015, #1556).

Input is a list of transaction page bodies (objects with ``data``; a bare
list is malformed and rejected) already fetched by the adapter. No I/O, DB, network or logging.

Sign convention (provider signs are PRESERVED, never negated or recomputed)
---------------------------------------------------------------------------
``cash_effect``      signed change of the account's cash balance in
                     ``cash_currency``: positive = cash in, negative = cash out.
                     It is the provider ``amount``. The reported ``fee`` is kept
                     separately and is NOT subtracted again (PRD 10).
``quantity_effect``  signed change in units held of the activity's instrument:
                     positive = more held, negative = fewer. It is the provider
                     ``units``. For a split it is the provider delta; for an
                     option lifecycle event it is the option contract quantity.

Expected signs per kind (a contradiction is flagged ``sign_conflict_*`` and
staged, never flipped): buy cash<=0 qty>=0; sell cash>=0 qty<=0; dividend and
interest cash>=0 (income); fee cash<=0; reinvestment cash<=0 qty>=0 (income is
counted by the linked dividend, once); transfer_in cash>=0; transfer_out
cash<=0 (transfers and journals are not performance); split cash == 0;
reversal keeps its provider signs (an offsetting entry). Option expiration,
assignment and exercise are quarantined (no derived equity trade or lot).
Unknown or missing types keep ``kind="unknown"`` with a coverage note and are
never classified as buy/sell.

Absent values stay distinct in ``states``: ``zero``, ``present``, ``null``,
``missing`` or ``unsupported`` (floats, NaN/Infinity, unparsable text).
Decimals are built from strings only; floats are rejected as unsupported.

Dates: a bare date or local-midnight timestamp is date-only (no time invented);
other timestamps keep the provider's local date and carry the UTC instant. Settlement date is carried only when given.

Identity (PRD 11.2): key = sha256(source, account, provider id). Id-less
records use a fingerprint of their economic content plus an occurrence index
among identical records; any group larger than one is flagged
``ambiguous_identical_records`` for review. Same id + same content is a replay;
same id + changed content is a correction: a new revision linking the prior
revision's content hash, the prior returned as ``superseded``. Cancelled
provider records are explicit (``status="cancelled"``) and count as zero.
Records absent from a batch are never treated as deleted.

``content_hash`` covers economic content (not description text) plus the
normalizer version; ``batch_hash`` covers the sorted (identity, revision,
content) triples, so it is order-independent.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any

from portfolio_utils.import_wizard.masking import mask_account_number
from portfolio_utils.snaptrade_normalize import activity_types as at
from portfolio_utils.snaptrade_normalize._common import parse_amount
from portfolio_utils.snaptrade_normalize.activity_types import (
    ActivityBatch,
    ActivityNormalizationError,
    NormalizedActivity,
    Raw,
)
from portfolio_utils.snaptrade_normalize.types import (
    MISSING,
    FieldState,
    NormalizationError,
    ScaleSpec,
)

_CURRENCY = re.compile(r"[A-Z]{3}")
_INSTRUMENT_KEYS = (
    "kind",
    "id",
    "symbol",
    "option_type",
    "strike_price",
    "expiration_date",
    "multiplier",
)


def _sha(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _canon_dec(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _decimal(
    rec: Raw, key: str, precision: tuple[int, int]
) -> tuple[Decimal | None, str]:
    """Return (value, state) for a decimal field.

    Parsing is ``_common.parse_amount`` (shared with FS-014) so both
    normalizers accept exactly the same text. Anything it rejects (floats,
    exponent form, padding, excess digits, NaN) is ``unsupported``.
    """
    try:
        amount = parse_amount(
            rec.get(key, MISSING), ScaleSpec(precision[0], precision[1]), key
        )
    except NormalizationError:
        return None, "unsupported"
    if amount.state is FieldState.ABSENT:
        return None, "missing"
    if amount.state is FieldState.NULL:
        return None, "null"
    value = amount.value
    return value, ("zero" if value == 0 else "present")


def _parse_date(raw: Any) -> tuple[date | None, str | None, str | None, str]:
    """Return (date, precision, utc time text, state)."""
    if raw is None:
        return None, None, None, "null"
    if not isinstance(raw, str) or not raw.strip():
        return None, None, None, "unsupported"
    text = raw.strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text), "date", None, "present"
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, None, None, "unsupported"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    # The provider's own calendar date is kept (no UTC conversion before the
    # date is taken); ``event_time`` carries the UTC instant separately.
    if parsed.time() == time(0):
        return parsed.date(), "date", None, "present"
    utc = parsed.astimezone(timezone.utc)
    return parsed.date(), "datetime", utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "present"


def _instrument(rec: Raw) -> tuple[str | None, dict[str, str] | None]:
    inst = rec.get("instrument")
    if not isinstance(inst, dict):
        return None, None
    out = {k: str(inst[k]) for k in _INSTRUMENT_KEYS if inst.get(k) is not None}
    under = inst.get("underlying")
    if isinstance(under, dict):
        for src, dst in (("id", "underlying_id"), ("symbol", "underlying_symbol")):
            if under.get(src) is not None:
                out[dst] = str(under[src])
    kind = inst.get("kind")
    return (str(kind) if kind is not None else None), (out or None)


def _currency(rec: Raw) -> tuple[str, str]:
    """Return (ISO code or XXX, state); an unreported currency is never USD."""
    code, state = _currency_raw(rec)
    return (code or at.CCY_NOT_REPORTED), state


def _currency_raw(rec: Raw) -> tuple[str | None, str]:
    priced = rec.get("priced_in")
    if priced is None:
        priced = rec.get("currency")
        if isinstance(priced, dict) and "kind" not in priced:
            priced = {"kind": "cash", **priced}
    if not isinstance(priced, dict):
        return None, ("missing" if "priced_in" not in rec else "null")
    if priced.get("kind", "cash") != "cash" or not isinstance(priced.get("code"), str):
        return None, "unsupported"
    code = priced["code"].strip().upper()
    if not (code.isascii() and _CURRENCY.fullmatch(code)):
        return None, "unsupported"
    return code, "present"


def _clean_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _identity_key(source: str, account_ref: str, pid: str) -> str:
    return _sha("snaptrade-activity-id", source, account_ref, pid)


def _sign_conflict(value: Decimal | None, expected: int) -> bool:
    if value is None or expected == 0 or value == 0:
        return False
    return (value > 0) != (expected > 0)


class _Parsed:
    """Intermediate parse of one raw record (identity not yet resolved)."""

    __slots__ = ("pid", "fields", "content_hash", "payload", "target_id")

    def __init__(self, pid, fields, content_hash, payload, target_id):
        self.pid = pid
        self.fields = fields
        self.content_hash = content_hash
        self.payload = payload
        self.target_id = target_id


def _state_of(raw: Any) -> str:
    """Presence state of a field we do not parse; never exposes the value."""
    if raw is None:
        return "null"
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        try:
            return "zero" if Decimal(raw) == 0 else "present"
        except ArithmeticError:
            return "unsupported"
    return "unsupported"


def _parse(rec: Raw, source: str, account_ref: str) -> _Parsed:
    pid = _clean_id(rec.get("transaction_id", rec.get("id")))
    raw_type = rec.get("type")
    original_type = raw_type if isinstance(raw_type, str) else None
    rule = at.RULES.get((original_type or "").strip().upper())
    notes: list[str] = []
    flags: list[str] = []
    if original_type is None:
        notes.append("type_missing")
    if rule is None:
        kind = at.KIND_UNKNOWN
        lifecycle = "event"
        if original_type is not None:
            notes.append("unknown_type")
        income = False
        flow = True
    else:
        kind, lifecycle = rule.kind, rule.lifecycle
        income, flow = rule.income, rule.performance_flow
        notes.extend(rule.notes)

    cash, s_cash = _decimal(rec, "amount", at.MONEY_PRECISION)
    qty, s_qty = _decimal(rec, "units", at.UNITS_PRECISION)
    price, s_price = _decimal(rec, "price", at.PRICE_PRECISION)
    fee, s_fee = _decimal(rec, "fee", at.MONEY_PRECISION)
    fx, s_fx = _decimal(rec, "fx_rate", at.RATE_PRECISION)
    ccy, s_ccy = _currency(rec)
    d, precision, time_txt, s_date = _parse_date(rec.get("date", None))
    if "date" not in rec:
        s_date = "missing"
    settle = None
    s_settle = None
    if rec.get("settlement_date") is not None:
        settle, _p, _t, s_settle = _parse_date(rec.get("settlement_date"))
    inst_kind, inst = _instrument(rec)

    states = {
        "amount": s_cash,
        "units": s_qty,
        "price": s_price,
        "fee": s_fee,
        "fx_rate": s_fx,
        "currency": s_ccy,
        "date": s_date,
    }
    if s_settle == "unsupported":
        states["settlement_date"] = s_settle
    for name, state in states.items():
        if state == "unsupported":
            flags.append(f"unsupported_{name}")

    if rule is not None and (rule.cash_sign or rule.qty_sign):
        # The rule depends on these facts: absence must never publish as zero.
        if rule.cash_sign and s_cash in ("missing", "null"):
            flags.append("missing_amount")
        if rule.qty_sign and s_qty in ("missing", "null"):
            flags.append("missing_units")
        if s_date in ("missing", "null"):
            flags.append("missing_date")
    if rule is not None:
        if _sign_conflict(cash, rule.cash_sign):
            flags.append("sign_conflict_cash")
        if _sign_conflict(qty, rule.qty_sign):
            flags.append("sign_conflict_units")
        if rule.zero_cash and cash is not None and cash != 0:
            flags.append("sign_conflict_cash")
    if kind in ("transfer_in", "transfer_out"):
        flags.append("transfer_counterpart_unmatched")
    # #1662: a wash-sale field is never modelled or kept; its presence holds the
    # record (key names and states only, never the amount).
    wash_fields = sorted(k for k in rec if isinstance(k, str) and "wash" in k.lower())
    for name in wash_fields:
        states[name] = _state_of(rec[name])
    if wash_fields:
        notes.append(at.NOTE_WASH_SALE_FIELD)
        flags.append(at.NOTE_WASH_SALE_FIELD)

    target_id = None
    if kind == "reversal":
        for key in at.REVERSAL_TARGET_KEYS:
            target_id = _clean_id(rec.get(key))
            if target_id:
                break
        if target_id is None:
            flags.append("reversal_target_unlinked")

    status_raw = rec.get("status")
    cancelled = (
        isinstance(status_raw, str)
        and status_raw.strip().upper() in at.CANCELLED_STATUSES
    )
    status = at.STATUS_CANCELLED if cancelled else at.STATUS_EFFECTIVE

    payload = {
        "v": at.NORMALIZER_VERSION,
        "type": original_type,
        "kind": kind,
        "date": d.isoformat() if d else None,
        "precision": precision,
        "time": time_txt,
        "settle": settle.isoformat() if settle else None,
        "cash": _canon_dec(cash),
        "qty": _canon_dec(qty),
        "price": _canon_dec(price),
        "fee": _canon_dec(fee),
        "fx": _canon_dec(fx),
        "ccy": ccy,
        "inst": inst,
        "states": states,
        "status": status,
        "target": target_id,
    }
    content_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    fields = {
        "original_type": original_type,
        "kind": kind,
        "lifecycle": lifecycle,
        "cash_effect": cash,
        "cash_currency": ccy,
        "quantity_effect": qty,
        "price": price,
        "fee": fee,
        "fx_rate": fx,
        "event_date": d,
        "date_precision": precision,
        "event_time": time_txt,
        "settlement_date": settle,
        "instrument_kind": inst_kind,
        "instrument": inst,
        "states": states,
        "income_effect": income,
        "performance_flow": flow,
        "status": status,
        "flags": flags,
        "notes": notes,
    }
    if original_type is not None and rule is None:
        fields["notes"] = [
            f"unknown_type:{original_type}" if n == "unknown_type" else n for n in notes
        ]
    return _Parsed(pid, fields, content_hash, payload, target_id)


def _extract_records(pages: Sequence[Any]) -> tuple[list[Raw], list[int | None]]:
    records: list[Raw] = []
    totals: list[int | None] = []
    for p_idx, page in enumerate(pages):
        if not isinstance(page, dict):
            raise ActivityNormalizationError(f"page {p_idx}: not an object")
        data = page.get("data")
        pag = page.get("pagination")
        total = pag.get("total") if isinstance(pag, dict) else None
        totals.append(total if isinstance(total, int) else None)
        if not isinstance(data, list):
            raise ActivityNormalizationError(f"page {p_idx}: 'data' is not a list")
        for r_idx, rec in enumerate(data):
            if not isinstance(rec, dict):
                raise ActivityNormalizationError(
                    f"page {p_idx} record {r_idx}: not an object"
                )
            records.append(rec)
    return records, totals


def _build(
    parsed: _Parsed,
    *,
    source: str,
    account_ref: str,
    masked: str,
    identity_key: str,
    identity_kind: str,
    occurrence: int,
    extra_flags: Iterable[str],
    status: str | None,
    revision: int,
    outcome: str,
    supersedes: str | None,
) -> NormalizedActivity:
    f = parsed.fields
    flags = tuple(sorted(set(f["flags"]) | set(extra_flags)))
    reverses = (
        _identity_key(source, account_ref, parsed.target_id)
        if parsed.target_id
        else None
    )
    return NormalizedActivity(
        source=source,
        account_masked=masked,
        identity_key=identity_key,
        identity_kind=identity_kind,
        provider_activity_id=parsed.pid,
        occurrence_index=occurrence,
        original_type=f["original_type"],
        kind=f["kind"],
        lifecycle=f["lifecycle"],
        cash_effect=f["cash_effect"],
        cash_currency=f["cash_currency"],
        quantity_effect=f["quantity_effect"],
        price=f["price"],
        fee=f["fee"],
        fx_rate=f["fx_rate"],
        event_date=f["event_date"],
        date_precision=f["date_precision"],
        event_time=f["event_time"],
        settlement_date=f["settlement_date"],
        instrument_kind=f["instrument_kind"],
        instrument=f["instrument"],
        states=dict(f["states"]),
        income_effect=f["income_effect"],
        performance_flow=f["performance_flow"],
        status=status or f["status"],
        revision=revision,
        outcome=outcome,
        content_hash=parsed.content_hash,
        supersedes_content_hash=supersedes,
        reverses_identity_key=reverses,
        review_flags=flags,
        coverage_notes=tuple(sorted(set(f["notes"]))),
    )


def normalize_activity_pages(
    pages: Sequence[Any],
    *,
    account_ref: str,
    source: str = at.DEFAULT_SOURCE,
    prior: Iterable[NormalizedActivity] = (),
) -> ActivityBatch:
    """Normalize transaction ``pages`` for one account into an ``ActivityBatch``.

    ``prior`` holds revisions already stored for this account/source; it is
    used to classify records as new, replay or correction. Page and record
    order never affect the result.
    """
    records, totals = _extract_records(pages)
    masked = mask_account_number(account_ref)

    # Highest revision per identity. Ties (e.g. the two rev-1 records of a
    # same-batch conflict) are kept together and ordered by content hash, so
    # the result never depends on the iteration order of ``prior``.
    tops: dict[str, list[NormalizedActivity]] = {}
    for p in prior:
        group = tops.setdefault(p.identity_key, [])
        if not group or p.revision > group[0].revision:
            tops[p.identity_key] = [p]
        elif p.revision == group[0].revision:
            group.append(p)
    for group in tops.values():
        group.sort(key=lambda a: a.content_hash)
    latest = {k: g[0] for k, g in tops.items()}

    parsed_all = [_parse(r, source, account_ref) for r in records]
    by_id: dict[str, dict[str, _Parsed]] = {}
    idless: dict[str, list[_Parsed]] = {}
    raw_with_id = 0
    for parsed in parsed_all:
        if parsed.pid is None:
            idless.setdefault(parsed.content_hash, []).append(parsed)
        else:
            raw_with_id += 1
            by_id.setdefault(parsed.pid, {}).setdefault(parsed.content_hash, parsed)

    out: list[NormalizedActivity] = []
    superseded: list[NormalizedActivity] = []
    counts: Counter[str] = Counter(
        {"new": 0, "replay": 0, "correction": 0, "conflicts": 0, "page_duplicates": 0}
    )
    distinct_id_records = sum(len(v) for v in by_id.values())
    counts["page_duplicates"] += raw_with_id - distinct_id_records

    def classify(
        key: str, parsed: _Parsed
    ) -> tuple[str, int, str | None, tuple[str, ...]]:
        prior_rev = latest.get(key)
        if prior_rev is None:
            counts["new"] += 1
            return at.OUTCOME_NEW, 1, None, ()
        if any(p.status == at.STATUS_CONFLICT for p in tops[key]):
            # An unresolved same-batch conflict is never a replay: whatever
            # arrives next is a correction that must be reviewed.
            counts["correction"] += 1
            return (
                at.OUTCOME_CORRECTION,
                prior_rev.revision + 1,
                prior_rev.content_hash,
                ("prior_conflict_unresolved",),
            )
        if prior_rev.content_hash == parsed.content_hash:
            counts["replay"] += 1
            return (
                at.OUTCOME_REPLAY,
                prior_rev.revision,
                prior_rev.supersedes_content_hash,
                (),
            )
        counts["correction"] += 1
        return (
            at.OUTCOME_CORRECTION,
            prior_rev.revision + 1,
            prior_rev.content_hash,
            (),
        )

    for pid in sorted(by_id):
        variants = by_id[pid]
        key = _identity_key(source, account_ref, pid)
        if len(variants) > 1:
            for chash in sorted(variants):
                counts["conflicts"] += 1
                out.append(
                    _build(
                        variants[chash],
                        source=source,
                        account_ref=account_ref,
                        masked=masked,
                        identity_key=key,
                        identity_kind="provider_id",
                        occurrence=1,
                        extra_flags=("conflicting_content_same_batch",),
                        status=at.STATUS_CONFLICT,
                        revision=1,
                        outcome=at.OUTCOME_CONFLICT,
                        supersedes=None,
                    )
                )
            continue
        (parsed,) = variants.values()
        outcome, rev, sup, cflags = classify(key, parsed)
        act = _build(
            parsed,
            source=source,
            account_ref=account_ref,
            masked=masked,
            identity_key=key,
            identity_kind="provider_id",
            occurrence=1,
            extra_flags=cflags,
            status=None,
            revision=rev,
            outcome=outcome,
            supersedes=sup,
        )
        if outcome == at.OUTCOME_CORRECTION:
            for old in tops[key]:
                superseded.append(
                    _replace_status(old, at.STATUS_SUPERSEDED, act.content_hash)
                )
        out.append(act)

    for chash in sorted(idless):
        group = idless[chash]
        fp = _sha("snaptrade-activity-fp", source, account_ref, chash)
        for occ in range(1, len(group) + 1):
            parsed = group[occ - 1]
            key = _sha("snaptrade-activity-fpkey", fp, str(occ))
            outcome, rev, sup, cflags = classify(key, parsed)
            out.append(
                _build(
                    parsed,
                    source=source,
                    account_ref=account_ref,
                    masked=masked,
                    identity_key=key,
                    identity_kind="fingerprint",
                    occurrence=occ,
                    extra_flags=(
                        ("ambiguous_identical_records",) if len(group) > 1 else ()
                    )
                    + cflags,
                    status=None,
                    revision=rev,
                    outcome=outcome,
                    supersedes=sup,
                )
            )

    out.sort(key=lambda a: (a.identity_key, a.revision, a.content_hash))
    superseded.sort(key=lambda a: (a.identity_key, a.revision, a.content_hash))

    notes: list[str] = []
    known_totals = {t for t in totals if t is not None}
    if len(known_totals) == 1 and len(out) != next(iter(known_totals)):
        notes.append("pagination_count_mismatch")

    kind_counts = dict(sorted(Counter(a.kind for a in out).items()))
    unknown = tuple(
        sorted({a.original_type or "" for a in out if a.kind == at.KIND_UNKNOWN} - {""})
    )
    dates = [a.event_date for a in out if a.event_date is not None]
    date_range = (min(dates), max(dates)) if dates else None
    batch_hash = _sha(
        at.NORMALIZER_VERSION,
        *[f"{a.identity_key}:{a.revision}:{a.content_hash}" for a in out],
    )
    return ActivityBatch(
        normalizer_version=at.NORMALIZER_VERSION,
        batch_hash=batch_hash,
        activities=tuple(out),
        superseded=tuple(superseded),
        counts=dict(counts),
        kind_counts=kind_counts,
        unknown_types=unknown,
        date_range=date_range,
        coverage_notes=tuple(notes),
    )


def _replace_status(
    old: NormalizedActivity, status: str, by_hash: str
) -> NormalizedActivity:
    return dataclasses.replace(old, status=status, superseded_by_content_hash=by_hash)
