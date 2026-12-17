"""Pure normalizer for ``GET /accounts`` (FS-014, #1555)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from portfolio_utils.import_wizard.masking import mask_account_number

from . import types as t
from ._common import (
    canon_amount,
    canon_sort,
    content_hash,
    get,
    optional_str,
    parse_amount,
    parse_currency,
    require_mapping,
    require_str,
)


@dataclass(frozen=True)
class NormalizedAccount:
    """One provider account. The full number is never retained."""

    provider_account_id: str
    connection_id: str | None
    institution_name: str | None
    number_masked: str
    name: str | None = field(repr=False)
    institution_account_id: str | None = field(repr=False)
    status: str | None
    raw_type: str | None
    category: str | None
    is_paper: bool | None
    reported_total: t.Amount
    reported_total_currency: str
    holdings_initial_sync_completed: bool | None
    holdings_unavailable: bool | None
    transactions_initial_sync_completed: bool | None

    def canonical(self) -> dict[str, Any]:
        """Stable dict used for hashing (masked number only)."""
        return {
            "id": self.provider_account_id,
            "conn": self.connection_id,
            "inst": self.institution_name,
            "num": self.number_masked,
            "name": self.name,
            "inst_acct": self.institution_account_id,
            "status": self.status,
            "raw_type": self.raw_type,
            "category": self.category,
            "paper": self.is_paper,
            "total": canon_amount(self.reported_total),
            "total_ccy": self.reported_total_currency,
            "h_init": self.holdings_initial_sync_completed,
            "h_unavail": self.holdings_unavailable,
            "t_init": self.transactions_initial_sync_completed,
        }


@dataclass(frozen=True)
class AccountsNormalization:
    """Normalized account list with coverage notes and a content hash."""

    accounts: tuple[NormalizedAccount, ...]
    notes: tuple[t.CoverageNote, ...]
    normalizer_version: str
    content_hash: str

    def canonical(self) -> dict[str, Any]:
        """Canonical dict (what the hash covers)."""
        return {
            "accounts": [a.canonical() for a in self.accounts],
            "notes": [[n.code, n.subject] for n in self.notes],
        }


def _bool(raw: Any, path: str) -> bool | None:
    if raw is None or raw is t.MISSING:
        return None
    if not isinstance(raw, bool):
        raise t.NormalizationError(path, "expected_boolean")
    return raw


def _account(raw: Any, idx: int) -> tuple[NormalizedAccount, list[t.CoverageNote]]:
    path = f"accounts[{idx}]"
    acct = require_mapping(raw, path)
    pid = require_str(get(acct, "id"), f"{path}.id")
    number = get(acct, "number")
    masked = mask_account_number(number) if isinstance(number, str) else "****"
    sync = get(acct, "sync_status")
    sync = sync if isinstance(sync, dict) else {}
    holdings = get(sync, "holdings")
    holdings = holdings if isinstance(holdings, dict) else {}
    txs = get(sync, "transactions")
    txs = txs if isinstance(txs, dict) else {}
    bal = get(acct, "balance")
    bal = bal if isinstance(bal, dict) else {}
    total_raw = get(bal, "total")
    if isinstance(total_raw, dict):
        total = parse_amount(
            get(total_raw, "amount"),
            t.MONEY,
            f"{path}.balance.total.amount",
        )
        ccy_raw = get(total_raw, "currency")
        ccy = (
            t.CURRENCY_NOT_REPORTED
            if ccy_raw is None or ccy_raw is t.MISSING
            else parse_currency(ccy_raw, f"{path}.balance.total.currency")
        )
    else:
        total = parse_amount(total_raw, t.MONEY, path)
        ccy = t.CURRENCY_NOT_REPORTED
    h_init = _bool(get(holdings, "initial_sync_completed"), f"{path}.sync.holdings")
    h_unavail = _bool(get(holdings, "holdings_unavailable"), f"{path}.sync.holdings")
    t_init = _bool(get(txs, "initial_sync_completed"), f"{path}.sync.transactions")
    notes: list[t.CoverageNote] = []
    if h_init is False:
        notes.append(t.CoverageNote(t.NOTE_INITIAL_SYNC_INCOMPLETE, pid))
    if h_unavail:
        notes.append(t.CoverageNote(t.NOTE_HOLDINGS_UNAVAILABLE, pid))
    return (
        NormalizedAccount(
            provider_account_id=pid,
            connection_id=optional_str(
                get(acct, "brokerage_authorization"), f"{path}.connection"
            ),
            institution_name=optional_str(get(acct, "institution_name"), path),
            number_masked=masked,
            name=optional_str(get(acct, "name"), f"{path}.name"),
            institution_account_id=optional_str(
                get(acct, "institution_account_id"), path
            ),
            status=optional_str(get(acct, "status"), f"{path}.status"),
            raw_type=optional_str(get(acct, "raw_type"), path),
            category=optional_str(get(acct, "account_category"), path),
            is_paper=_bool(get(acct, "is_paper"), f"{path}.is_paper"),
            reported_total=total,
            reported_total_currency=ccy,
            holdings_initial_sync_completed=h_init,
            holdings_unavailable=h_unavail,
            transactions_initial_sync_completed=t_init,
        ),
        notes,
    )


def normalize_accounts(raw: Any) -> AccountsNormalization:
    """Normalize a ``GET /accounts`` body (a JSON array) deterministically."""
    if not isinstance(raw, list):
        raise t.NormalizationError("accounts", "expected_array")
    accounts: list[NormalizedAccount] = []
    notes: list[t.CoverageNote] = []
    for idx, item in enumerate(raw):
        acct, acct_notes = _account(item, idx)
        accounts.append(acct)
        notes.extend(acct_notes)
    accounts.sort(key=lambda a: a.provider_account_id)
    id_counts = Counter(a.provider_account_id for a in accounts)
    for acct_id, n in sorted(id_counts.items()):
        if n > 1:
            notes.append(t.CoverageNote(t.NOTE_DUPLICATE_PROVIDER_ACCOUNT_ID, acct_id))
    seen: dict[str, list[NormalizedAccount]] = {}
    for a in accounts:
        if a.institution_account_id:
            seen.setdefault(a.institution_account_id, []).append(a)
    for group in seen.values():
        conns = {a.connection_id for a in group}
        if len(group) > 1 and len(conns) > 1:
            for a in group:
                notes.append(
                    t.CoverageNote(
                        t.NOTE_POSSIBLE_DUPLICATE_ACCOUNT, a.provider_account_id
                    )
                )
    notes.sort(key=lambda n: (n.code, n.subject or ""))
    result_notes = tuple(notes)
    digest = content_hash(
        "accounts",
        {
            "accounts": [a.canonical() for a in accounts],
            "notes": canon_sort([[n.code, n.subject] for n in result_notes]),
        },
    )
    return AccountsNormalization(
        accounts=tuple(accounts),
        notes=result_notes,
        normalizer_version=t.NORMALIZER_VERSION,
        content_hash=digest,
    )
