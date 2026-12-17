"""Adapters into comparable evidence (FS-027, #1568).

CSV side: ``import_wizard`` staged records (``fidelity_history.extract_activity``
rows for ``account_activity`` and ``importers.extract_fidelity`` rows for
``Portfolio_Positions``). API side: FS-014/015 normalized SnapTrade records.

Account ids are mapped through an owner-approved mapping (``account_source_links``
with ``link_state='included'``); unmapped records are counted, never guessed.
Numbers become ``Decimal`` from text; float CSV position values go through
``str`` (shortest round-trip), never binary arithmetic.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from portfolio_utils.import_wizard.importers import CORRECTION, StagedRecord
from portfolio_utils.snaptrade_normalize import types as t
from portfolio_utils.snaptrade_normalize.activity_types import (
    STATUS_CONFLICT,
    NormalizedActivity,
)
from portfolio_utils.snaptrade_normalize.positions import (
    NormalizedInstrument,
    PositionsSnapshot,
)

from .types import (
    RESOURCE_ACTIVITIES,
    RESOURCE_POSITIONS,
    SOURCE_CSV_IMPORT,
    SOURCE_SNAPTRADE,
    Evidence,
    InstrumentRef,
    SnapshotEvidence,
    sha256_json,
)

# Fidelity history action (``fidelity_history.ACTION_RULES``) -> comparable kind.
# Versioned data; "transfer" resolves by cash sign, anything else is unknown.
CSV_ACTION_KIND: dict[str, str] = {
    "buy": "buy",
    "sell": "sell",
    "dividend": "dividend",
    "cap_gain_dist": "dividend",
    "interest": "interest",
    "reinvestment": "reinvestment",
    "fee": "fee",
    "tax_withheld": "tax_withheld",
    "contribution": "transfer_in",
    "distribution": "transfer_out",
}

# FS-015 activity ``states`` vocabulary -> FieldState.
_STATE = {
    "zero": t.FieldState.VALUE,
    "present": t.FieldState.VALUE,
    "null": t.FieldState.NULL,
    "missing": t.FieldState.ABSENT,
    "unsupported": t.FieldState.UNSUPPORTED,
}
_INCOMPLETE_NOTES = frozenset(
    {t.NOTE_INITIAL_SYNC_INCOMPLETE, t.NOTE_HOLDINGS_UNAVAILABLE}
)
_POSITION_FLAG_NOTES = frozenset(
    {t.NOTE_UNSUPPORTED_INSTRUMENT, t.NOTE_IDENTITY_UNRESOLVED}
)


def _dec(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise TypeError("bad_number")
    try:
        value = Decimal(raw if isinstance(raw, (str, int, Decimal)) else str(raw))
    except InvalidOperation as exc:
        raise ValueError("bad_number") from exc
    if not value.is_finite():
        raise ValueError("bad_number")
    return value


def _amount(raw: Any) -> t.Amount:
    value = _dec(raw)
    if value is None:
        return t.Amount(t.FieldState.ABSENT)
    return t.Amount(t.FieldState.VALUE, value)


def _bump(skipped: dict[str, int], reason: str) -> None:
    skipped[reason] = skipped.get(reason, 0) + 1


def _csv_flags(rec: StagedRecord) -> tuple[str, ...]:
    return ("csv_correction",) if any(k == CORRECTION for k, _ in rec.flags) else ()


def csv_activity_evidence(
    records: Iterable[StagedRecord],
    account_map: Mapping[str, str],
    source_kind: str = SOURCE_CSV_IMPORT,
    approved: bool = True,
) -> tuple[tuple[Evidence, ...], dict[str, int]]:
    """Map staged ``account_activity`` records to evidence; count skips."""
    out: list[Evidence] = []
    skipped: dict[str, int] = {}
    for rec in records:
        v = rec.values
        account = account_map.get(v.get("account_name", ""))
        if account is None:
            _bump(skipped, "unmapped_account")
            continue
        if not v.get("trade_date") or not v.get("fingerprint"):
            _bump(skipped, "missing_date_or_fingerprint")
            continue
        try:
            cash = _amount(v.get("amount"))
            qty = _amount(v.get("quantity"))
        except (TypeError, ValueError):
            _bump(skipped, "bad_number")
            continue
        action = v.get("action") or "other"
        kind = CSV_ACTION_KIND.get(action, "unknown")
        if action == "transfer":
            sign = 0 if cash.value is None else (cash.value > 0) - (cash.value < 0)
            kind = {1: "transfer_in", -1: "transfer_out"}.get(sign, "unknown")
        symbol = (v.get("symbol") or "").strip().upper() or None
        out.append(
            Evidence.build(
                fact_key=f"{source_kind}:{v['fingerprint']}",
                source_kind=source_kind,
                resource=RESOURCE_ACTIVITIES,
                account_id=account,
                effective_date=date.fromisoformat(str(v["trade_date"])[:10]),
                kind=kind,
                instrument=None if symbol is None else InstrumentRef(None, symbol),
                quantity=qty,
                cash=cash,
                currency=v.get("currency") or t.CURRENCY_NOT_REPORTED,
                approved=approved,
                flags=_csv_flags(rec),
            )
        )
    return tuple(sorted(out, key=lambda e: e.evidence_id)), skipped


def csv_position_snapshots(
    records: Iterable[StagedRecord],
    account_map: Mapping[str, str],
    source_kind: str = SOURCE_CSV_IMPORT,
    approved: bool = True,
    currency: str = "USD",
) -> tuple[tuple[SnapshotEvidence, ...], dict[str, int]]:
    """Group staged ``Portfolio_Positions`` rows into per-account snapshots.

    A Fidelity positions export is a whole-account file, so each group is
    marked complete. Rows that are lots of one instrument stay separate rows
    (the engine holds them as ambiguous rather than summing them).
    """
    skipped: dict[str, int] = {}
    groups: dict[tuple[str, date], list[Evidence]] = defaultdict(list)
    occurrences: dict[tuple, int] = defaultdict(int)
    for rec in records:
        v = rec.values
        account = account_map.get(v.get("account_name", ""))
        if account is None:
            _bump(skipped, "unmapped_account")
            continue
        try:
            as_of = date.fromisoformat(str(v["snapshot_date"])[:10])
            qty = _amount(v.get("quantity"))
            value = _amount(v.get("current_value"))
        except (KeyError, TypeError, ValueError):
            _bump(skipped, "bad_row")
            continue
        symbol = (v.get("symbol") or "").strip().upper()
        occ_key = (account, as_of, symbol, str(v.get("acquired") or ""))
        occurrences[occ_key] += 1
        key = sha256_json([*map(str, occ_key), occurrences[occ_key]])[:32]
        groups[(account, as_of)].append(
            Evidence.build(
                fact_key=f"{source_kind}:pos:{key}",
                source_kind=source_kind,
                resource=RESOURCE_POSITIONS,
                account_id=account,
                effective_date=as_of,
                kind="position",
                instrument=InstrumentRef(None, symbol or None),
                quantity=qty,
                cash=value,
                currency=currency,
                approved=approved,
                flags=_csv_flags(rec),
            )
        )
    snaps = [
        SnapshotEvidence.build(
            source_kind=source_kind,
            account_id=account,
            as_of=as_of,
            complete=True,
            positions=tuple(rows),
            account_value=t.Amount(t.FieldState.ABSENT),
            currency=currency,
            approved=approved,
        )
        for (account, as_of), rows in sorted(groups.items())
    ]
    return tuple(snaps), skipped


def _api_instrument(ins: NormalizedInstrument) -> InstrumentRef:
    return InstrumentRef(ins.kind, ins.symbol, tuple(sorted(ins.identifiers)))


def snaptrade_position_snapshot(
    snapshot: PositionsSnapshot,
    account_id: str,
    balances_net_value: t.Amount | None = None,
    currency: str = "USD",
) -> SnapshotEvidence:
    """Map a normalized positions snapshot (plus optional broker net value)."""
    as_of = snapshot.as_of.date()
    positions = []
    dup_keys = {
        n.subject for n in snapshot.notes if n.code == t.NOTE_DUPLICATE_INSTRUMENT_ROWS
    }
    seen: dict[str, int] = defaultdict(int)
    for idx, p in enumerate(snapshot.positions):
        token = p.instrument.identity_key or f"row:{idx}"
        seen[token] += 1
        # Repeated rows of one instrument keep distinct fact keys (never
        # overwrite one another) and are flagged so the snapshot is held.
        dup = token in dup_keys or seen[token] > 1
        key = sha256_json(
            [account_id, as_of.isoformat(), token] + ([seen[token]] if dup else [])
        )[:32]
        if p.quantity.state is t.FieldState.VALUE and p.price.state is (
            t.FieldState.VALUE
        ):
            value = t.Amount(t.FieldState.VALUE, p.quantity.value * p.price.value)  # type: ignore[operator]
        else:
            value = t.Amount(t.FieldState.ABSENT)
        flags = tuple(
            "source_flagged" for n in p.notes if n.code in _POSITION_FLAG_NOTES
        )
        if not p.instrument.supported:
            flags += ("unsupported_instrument",)
        if dup and "source_flagged" not in flags:
            flags += ("source_flagged",)
        positions.append(
            Evidence.build(
                fact_key=f"{SOURCE_SNAPTRADE}:pos:{key}",
                source_kind=SOURCE_SNAPTRADE,
                resource=RESOURCE_POSITIONS,
                account_id=account_id,
                effective_date=as_of,
                kind="position",
                instrument=_api_instrument(p.instrument),
                quantity=p.quantity,
                cash=value,
                currency=p.currency,
                flags=flags,
                cash_equivalent=p.cash_equivalent,
            )
        )
    complete = not any(n.code in _INCOMPLETE_NOTES for n in snapshot.notes)
    return SnapshotEvidence.build(
        source_kind=SOURCE_SNAPTRADE,
        account_id=account_id,
        as_of=as_of,
        complete=complete,
        positions=tuple(positions),
        account_value=balances_net_value or t.Amount(t.FieldState.ABSENT),
        currency=currency,
        approved=False,
    )


def _state_amount(value: Decimal | None, state: str | None) -> t.Amount:
    fs = _STATE.get(state or "", t.FieldState.ABSENT)
    if fs is t.FieldState.VALUE and value is not None:
        return t.Amount(fs, value)
    return t.Amount(fs if fs is not t.FieldState.VALUE else t.FieldState.ABSENT)


def snaptrade_activity_evidence(
    activities: Iterable[NormalizedActivity], account_id: str
) -> tuple[tuple[Evidence, ...], dict[str, int]]:
    """Map normalized activity revisions (effective and superseded) to evidence.

    Returns ``(evidence, skipped)``. Same-batch conflicting records (status
    ``conflict``) get distinct fact keys and a ``source_conflict`` flag so they
    are held for review instead of colliding on one evidence id. A dateless
    revision borrows its date from another revision of the same activity and
    is flagged; with no date at all it is counted and skipped.
    """
    acts = list(activities)
    dates: dict[str, date] = {}
    for a in acts:
        if a.event_date is not None:
            dates.setdefault(a.identity_key, a.event_date)
    out = []
    skipped: dict[str, int] = {}
    for a in acts:
        inst = None
        if a.instrument:
            ids = tuple(
                (k, a.instrument[k])
                for k in ("figi", "cusip", "isin")
                if k in a.instrument
            )
            inst = InstrumentRef(None, a.instrument.get("symbol"), ids)
        flags: tuple[str, ...] = () if a.publishable else ("source_not_publishable",)
        event_date = a.event_date
        if event_date is None:
            event_date = dates.get(a.identity_key)
            if event_date is None:
                _bump(skipped, "missing_date")
                continue
            flags += ("dateless_revision",)
        fact_key = f"{SOURCE_SNAPTRADE}:{account_id}:{a.identity_key}"
        if a.status == STATUS_CONFLICT:
            fact_key += f":conflict:{a.content_hash[:16]}"
            flags += ("source_conflict",)
        out.append(
            Evidence.build(
                fact_key=fact_key,
                source_kind=SOURCE_SNAPTRADE,
                resource=RESOURCE_ACTIVITIES,
                account_id=account_id,
                effective_date=event_date,
                kind=a.kind,
                instrument=inst,
                quantity=_state_amount(a.quantity_effect, a.states.get("units")),
                cash=_state_amount(a.cash_effect, a.states.get("amount")),
                currency=a.cash_currency,
                revision=a.revision,
                status=a.status,
                flags=flags,
            )
        )
    return tuple(sorted(out, key=lambda e: e.evidence_id)), skipped
