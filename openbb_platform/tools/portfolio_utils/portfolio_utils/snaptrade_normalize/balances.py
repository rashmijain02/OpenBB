"""Pure normalizer for ``GET /accounts/{id}/balances/v2`` (FS-014, #1555).

Cash, buying power and margin loans stay in separate per-currency sections.
Buying power is never cash; nothing here sums across currencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import types as t
from ._common import (
    UNKNOWN_CURRENCIES,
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


@dataclass(frozen=True)
class CurrencyComponent:
    """An amount in exactly one currency (cash, buying power or margin loan)."""

    currency: str
    amount: t.Amount
    currency_known: bool
    basis: str | None = None

    def canonical(self) -> list[Any]:
        """Stable form for hashing."""
        return [
            self.currency,
            canon_amount(self.amount),
            self.currency_known,
            self.basis,
        ]


@dataclass(frozen=True)
class BalanceSection:
    """A list-valued balance field: absent / null / present (possibly empty)."""

    state: t.FieldState
    items: tuple[CurrencyComponent, ...] = ()


@dataclass(frozen=True)
class NormalizedBalances:
    """Balances v2 for one account at one provider as-of."""

    account_id: str
    as_of: datetime
    cash_or_margin: str | None
    net_value: t.Amount
    net_value_currency: str
    cash: BalanceSection
    buying_power: BalanceSection
    margin_loans: BalanceSection
    blocks_net_worth_publication: bool
    notes: tuple[t.CoverageNote, ...]
    normalizer_version: str
    content_hash: str

    def canonical(self) -> dict[str, Any]:
        """Canonical dict (what the hash covers)."""

        def sec(s: BalanceSection) -> list[Any]:
            return [s.state.value, [c.canonical() for c in s.items]]

        return {
            "acct": self.account_id,
            "as_of": self.as_of.isoformat(),
            "mode": self.cash_or_margin,
            "net": canon_amount(self.net_value),
            "net_ccy": self.net_value_currency,
            "cash": sec(self.cash),
            "bp": sec(self.buying_power),
            "margin": sec(self.margin_loans),
            "blocks": self.blocks_net_worth_publication,
            "notes": sorted([n.code, n.subject] for n in self.notes),
        }


def _section(
    raw: Any, path: str, notes: list[t.CoverageNote], account_id: str
) -> BalanceSection:
    if raw is t.MISSING:
        return BalanceSection(t.FieldState.ABSENT)
    if raw is None:
        return BalanceSection(t.FieldState.NULL)
    if not isinstance(raw, list):
        raise t.NormalizationError(path, "expected_array")
    items: list[CurrencyComponent] = []
    for idx, entry in enumerate(raw):
        p = f"{path}[{idx}]"
        row = require_mapping(entry, p)
        ccy = parse_currency(get(row, "currency"), f"{p}.currency")
        known = ccy not in UNKNOWN_CURRENCIES
        if not known:
            notes.append(t.CoverageNote(t.NOTE_UNKNOWN_CURRENCY, account_id))
        items.append(
            CurrencyComponent(
                currency=ccy,
                amount=parse_amount(get(row, "amount"), t.MONEY, f"{p}.amount"),
                currency_known=known,
                basis=optional_str(get(row, "basis"), f"{p}.basis"),
            )
        )
    ccys = [i.currency for i in items]
    for dup in sorted({c for c in ccys if ccys.count(c) > 1}):
        notes.append(
            t.CoverageNote(t.NOTE_DUPLICATE_CURRENCY_COMPONENT, f"{account_id}:{dup}")
        )
    items.sort(key=lambda i: (i.currency, i.basis or "", repr(i.canonical())))
    return BalanceSection(t.FieldState.VALUE, tuple(items))


def normalize_balances(raw: Any) -> NormalizedBalances:
    """Normalize one balances v2 body deterministically."""
    body = require_mapping(raw, "balances")
    account_id = require_str(get(body, "account_id"), "balances.account_id")
    fresh = get(body, "data_freshness")
    if not isinstance(fresh, dict):
        raise t.NormalizationError("balances.data_freshness", "required")
    as_of = parse_as_of(get(fresh, "as_of"), "balances.data_freshness.as_of")
    notes: list[t.CoverageNote] = []
    net_raw = get(body, "net_value")
    if isinstance(net_raw, dict):
        net = parse_amount(get(net_raw, "amount"), t.MONEY, "balances.net_value.amount")
        ccy_raw = get(net_raw, "currency")
        net_ccy = (
            t.CURRENCY_NOT_REPORTED
            if ccy_raw is None or ccy_raw is t.MISSING
            else parse_currency(ccy_raw, "balances.net_value.currency")
        )
    else:
        net = parse_amount(net_raw, t.MONEY, "balances.net_value")
        net_ccy = t.CURRENCY_NOT_REPORTED
    if net_ccy in UNKNOWN_CURRENCIES and net.state is t.FieldState.VALUE:
        notes.append(t.CoverageNote(t.NOTE_UNKNOWN_CURRENCY, account_id))
    cash = _section(get(body, "cash"), "balances.cash", notes, account_id)
    bp = _section(get(body, "buying_power"), "balances.buying_power", notes, account_id)
    margin = get(body, "margin")
    loans_raw = get(margin, "loan_balances") if isinstance(margin, dict) else margin
    loans = _section(loans_raw, "balances.margin.loan_balances", notes, account_id)
    notes.sort(key=lambda n: (n.code, n.subject or ""))
    blocks = any(n.code == t.NOTE_UNKNOWN_CURRENCY for n in notes)
    result = NormalizedBalances(
        account_id=account_id,
        as_of=as_of,
        cash_or_margin=optional_str(get(body, "cash_or_margin"), "balances.mode"),
        net_value=net,
        net_value_currency=net_ccy,
        cash=cash,
        buying_power=bp,
        margin_loans=loans,
        blocks_net_worth_publication=blocks,
        notes=tuple(notes),
        normalizer_version=t.NORMALIZER_VERSION,
        content_hash="",
    )
    digest = content_hash("balances", result.canonical())
    return NormalizedBalances(**{**result.__dict__, "content_hash": digest})
