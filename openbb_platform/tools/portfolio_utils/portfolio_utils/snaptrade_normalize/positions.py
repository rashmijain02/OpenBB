"""Pure normalizer for ``GET /accounts/{id}/positions/all`` (FS-014, #1555).

Identity is provider id + kind + identifiers, never ticker text alone. Cost
basis is the provider's aggregate figure; tax lots are never emitted (a later,
separately gated resource).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from . import types as t
from ._common import (
    canon_amount,
    content_hash,
    get,
    optional_str,
    parse_amount,
    parse_as_of,
    parse_currency,
    require_mapping,
    require_str,
)

# Initial analytics scope (PRD 10): equities, ETFs, mutual funds, plus cash.
SUPPORTED_KINDS = frozenset({"stock", "etf", "mutualfund", "cash"})

# A stock-plan award can arrive as kind ``stock`` (#1661). The wire shape is
# unconfirmed (AT-27), so this is a conservative text heuristic over the
# description and raw symbol; whole words only, so "PURSUIT" never matches.
# A match is labelled and held, never silently settled as owned shares.
_AWARD_TEXT = re.compile(
    r"\b(?:RSUs?|PSUs?|ESPP|UNVESTED|RESTRICTED[ -]STOCK(?:[ -]UNITS?)?"
    r"|STOCK[ -]AWARDS?|PERFORMANCE[ -]SHARES?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OptionTerms:
    """Option contract terms kept for an unsupported (visible) option position."""

    option_type: str | None
    strike: Decimal | None
    expiration_date: str | None
    multiplier: Decimal | None
    underlying_identity_key: str | None


@dataclass(frozen=True)
class NormalizedInstrument:
    """Instrument with provider identity. ``symbol`` is display-only."""

    identity_key: str | None
    provider_instrument_id: str | None
    kind: str
    identifiers: tuple[tuple[str, str], ...]
    symbol: str | None = field(repr=False)
    description: str | None = field(repr=False)
    exchange: str | None
    currency: str
    supported: bool
    option: OptionTerms | None = None

    def canonical(self) -> dict[str, Any]:
        """Stable dict for hashing."""
        opt = self.option
        return {
            "key": self.identity_key,
            "pid": self.provider_instrument_id,
            "kind": self.kind,
            "ids": [list(i) for i in self.identifiers],
            "symbol": self.symbol,
            "desc": self.description,
            "exch": self.exchange,
            "ccy": self.currency,
            "supported": self.supported,
            "option": (
                None
                if opt is None
                else [
                    opt.option_type,
                    None if opt.strike is None else format(opt.strike, "f"),
                    opt.expiration_date,
                    None if opt.multiplier is None else format(opt.multiplier, "f"),
                    opt.underlying_identity_key,
                ]
            ),
        }


@dataclass(frozen=True)
class NormalizedPosition:
    """One position row. ``cost_basis`` is the aggregate, never a lot."""

    account_id: str
    instrument: NormalizedInstrument
    quantity: t.Amount
    price: t.Amount
    cost_basis: t.Amount
    currency: str
    cash_equivalent: bool | None
    notes: tuple[t.CoverageNote, ...]

    def canonical(self) -> dict[str, Any]:
        """Stable dict for hashing."""
        return {
            "acct": self.account_id,
            "instrument": self.instrument.canonical(),
            "qty": canon_amount(self.quantity),
            "price": canon_amount(self.price),
            "basis": canon_amount(self.cost_basis),
            "ccy": self.currency,
            "cash_eq": self.cash_equivalent,
            "notes": sorted([n.code, n.subject] for n in self.notes),
        }


@dataclass(frozen=True)
class PositionsSnapshot:
    """A complete positions response for one account, with provenance."""

    account_id: str
    as_of: datetime
    positions: tuple[NormalizedPosition, ...]
    is_verified_empty: bool
    notes: tuple[t.CoverageNote, ...]
    normalizer_version: str
    content_hash: str

    def canonical(self) -> dict[str, Any]:
        """Canonical dict (what the hash covers)."""
        return {
            "acct": self.account_id,
            "as_of": self.as_of.isoformat(),
            "positions": [p.canonical() for p in self.positions],
            "empty": self.is_verified_empty,
            "notes": sorted([n.code, n.subject] for n in self.notes),
        }


def _identity_key(
    kind: str, pid: str | None, ids: tuple[tuple[str, str], ...]
) -> str | None:
    if pid:
        return f"snaptrade:{kind}:{pid}"
    if ids:
        scheme, value = ids[0]
        return f"snaptrade:{kind}:{scheme}:{value}"
    return None


def _identifiers(ins: dict[str, Any], path: str) -> tuple[tuple[str, str], ...]:
    found: set[tuple[str, str]] = set()
    figi = get(ins, "figi_instrument")
    if isinstance(figi, dict):
        code = optional_str(get(figi, "figi_code"), f"{path}.figi")
        if code:
            found.add(("figi", code))
    for scheme in ("cusip", "isin"):
        val = optional_str(get(ins, scheme), f"{path}.{scheme}")
        if val:
            found.add((scheme, val))
    return tuple(sorted(found))


def _instrument(
    raw: Any, path: str, fallback_ccy: str
) -> tuple[NormalizedInstrument, list[t.CoverageNote]]:
    ins = require_mapping(raw, path)
    kind = require_str(get(ins, "kind"), f"{path}.kind")
    notes: list[t.CoverageNote] = []
    if kind == "cash":
        code = parse_currency(get(ins, "code"), f"{path}.code")
        pid: str | None = code
        ids: tuple[tuple[str, str], ...] = ()
        symbol: str | None = code
        ccy = code
    else:
        pid = optional_str(get(ins, "id"), f"{path}.id")
        ids = _identifiers(ins, path)
        symbol = optional_str(get(ins, "symbol"), f"{path}.symbol")
        ccy_raw = get(ins, "currency")
        ccy = (
            fallback_ccy
            if ccy_raw is None or ccy_raw is t.MISSING
            else parse_currency(ccy_raw, f"{path}.currency")
        )
    key = _identity_key(kind, pid, ids)
    supported = kind in SUPPORTED_KINDS
    if supported and kind != "cash":
        award_text = " ".join(
            s
            for s in (
                optional_str(get(ins, "description"), f"{path}.description"),
                optional_str(get(ins, "raw_symbol"), f"{path}.raw_symbol"),
            )
            if s
        )
        if _AWARD_TEXT.search(award_text):
            supported = False
            notes.append(t.CoverageNote(t.NOTE_UNVESTED_AWARD_SUSPECTED, key or kind))
    subject = key or kind
    if key is None:
        notes.append(t.CoverageNote(t.NOTE_IDENTITY_UNRESOLVED, kind))
    if not supported:
        notes.append(t.CoverageNote(t.NOTE_UNSUPPORTED_INSTRUMENT, subject))
    option = None
    if kind == "option":
        und = get(ins, "underlying")
        und_key = None
        if isinstance(und, dict):
            und_key = _identity_key(
                require_str(get(und, "kind"), f"{path}.underlying.kind"),
                optional_str(get(und, "id"), f"{path}.underlying.id"),
                _identifiers(und, f"{path}.underlying"),
            )

        def dec(name: str, spec: t.ScaleSpec) -> Decimal | None:
            return parse_amount(get(ins, name), spec, f"{path}.{name}").value

        option = OptionTerms(
            option_type=optional_str(get(ins, "option_type"), path),
            strike=dec("strike_price", t.PRICE),
            expiration_date=optional_str(get(ins, "expiration_date"), path),
            multiplier=dec("multiplier", t.UNITS),
            underlying_identity_key=und_key,
        )
    return (
        NormalizedInstrument(
            identity_key=key,
            provider_instrument_id=pid,
            kind=kind,
            identifiers=ids,
            symbol=symbol,
            description=optional_str(get(ins, "description"), f"{path}.description"),
            exchange=optional_str(get(ins, "exchange"), f"{path}.exchange"),
            currency=ccy,
            supported=supported,
            option=option,
        ),
        notes,
    )


def _position(account_id: str, raw: Any, idx: int) -> NormalizedPosition:
    path = f"results[{idx}]"
    row = require_mapping(raw, path)
    notes: list[t.CoverageNote] = []
    ccy_raw = get(row, "currency")
    if ccy_raw is None or ccy_raw is t.MISSING:
        currency = t.CURRENCY_NOT_REPORTED
        notes.append(t.CoverageNote(t.NOTE_CURRENCY_NOT_PROVIDED, None))
    else:
        currency = parse_currency(ccy_raw, f"{path}.currency")
    instrument, ins_notes = _instrument(
        get(row, "instrument"), f"{path}.instrument", currency
    )
    notes.extend(ins_notes)
    cash_eq = get(row, "cash_equivalent")
    if cash_eq is t.MISSING or cash_eq is None:
        cash_eq = None
    elif not isinstance(cash_eq, bool):
        raise t.NormalizationError(f"{path}.cash_equivalent", "expected_boolean")
    if cash_eq:
        notes.append(
            t.CoverageNote(t.NOTE_CASH_EQUIVALENT_RECONCILE, instrument.identity_key)
        )
    lots = get(row, "tax_lots")
    if lots is not t.MISSING and lots is not None:
        notes.append(
            t.CoverageNote(t.NOTE_TAX_LOTS_NOT_EMITTED, instrument.identity_key)
        )
    return NormalizedPosition(
        account_id=account_id,
        instrument=instrument,
        quantity=parse_amount(get(row, "units"), t.UNITS, f"{path}.units"),
        price=parse_amount(get(row, "price"), t.PRICE, f"{path}.price"),
        # Aggregate basis (semantics per-unit vs total pending G1, FS-009 P4).
        cost_basis=parse_amount(get(row, "cost_basis"), t.MONEY, f"{path}.cost_basis"),
        currency=currency,
        cash_equivalent=cash_eq,
        notes=tuple(sorted(notes, key=lambda n: (n.code, n.subject or ""))),
    )


def normalize_positions(account_id: str, raw: Any) -> PositionsSnapshot:
    """Normalize one ``positions/all`` body deterministically.

    ``results`` and ``data_freshness.as_of`` are required: an omitted list is
    not an empty account. ``results == []`` is a verified empty account.
    """
    require_str(account_id, "account_id")
    body = require_mapping(raw, "positions")
    results = get(body, "results")
    if not isinstance(results, list):
        raise t.NormalizationError("positions.results", "expected_array")
    fresh = get(body, "data_freshness")
    if not isinstance(fresh, dict):
        raise t.NormalizationError("positions.data_freshness", "required")
    as_of = parse_as_of(get(fresh, "as_of"), "positions.data_freshness.as_of")
    positions = [_position(account_id, r, i) for i, r in enumerate(results)]
    positions.sort(key=_sort_key)
    notes: list[t.CoverageNote] = []
    keys = [p.instrument.identity_key for p in positions if p.instrument.identity_key]
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        notes.append(t.CoverageNote(t.NOTE_DUPLICATE_INSTRUMENT_ROWS, key))
    if any(not p.instrument.supported for p in positions):
        notes.append(t.CoverageNote(t.NOTE_UNSUPPORTED_INSTRUMENT, None))
    if any(
        n.code == t.NOTE_UNVESTED_AWARD_SUSPECTED for p in positions for n in p.notes
    ):
        notes.append(t.CoverageNote(t.NOTE_UNVESTED_AWARD_SUSPECTED, None))
    snap_notes = tuple(sorted(notes, key=lambda n: (n.code, n.subject or "")))
    result = PositionsSnapshot(
        account_id=account_id,
        as_of=as_of,
        positions=tuple(positions),
        is_verified_empty=not results,
        notes=snap_notes,
        normalizer_version=t.NORMALIZER_VERSION,
        content_hash="",
    )
    digest = content_hash("positions", result.canonical())
    return PositionsSnapshot(**{**result.__dict__, "content_hash": digest})


def _sort_key(p: NormalizedPosition) -> str:
    import json

    return json.dumps(p.canonical(), sort_keys=True)
