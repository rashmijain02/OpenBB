"""Synthetic builders for reconciliation tests (FS-027, #1568). No real data."""

# ruff: noqa: D103, D401, S311

from __future__ import annotations

from datetime import date
from decimal import Decimal

from portfolio_utils.portfolio_db.reconciliation import (
    Cutover,
    Evidence,
    InstrumentRef,
    SnapshotEvidence,
    build_precedence_table,
)
from portfolio_utils.snaptrade.normalize.types import Amount, FieldState

ACCT = "acct-0001"
OTHER = "acct-0002"
D0 = date(2026, 3, 2)
CUT = date(2026, 6, 1)
AFTER = date(2026, 6, 15)


def amt(value: str | None, state: FieldState = FieldState.VALUE) -> Amount:
    """Amount from text; ``None`` gives an ABSENT amount."""
    if value is None:
        return Amount(FieldState.ABSENT)
    return Amount(state, Decimal(value))


def inst(symbol: str | None = "AAA", kind=None, ids=()) -> InstrumentRef:
    """Instrument reference."""
    return InstrumentRef(kind=kind, symbol=symbol, identifiers=tuple(ids))


def act(
    source: str,
    key: str,
    day: date = D0,
    kind: str = "dividend",
    qty: str | None = "0",
    cash: str | None = "12.34",
    symbol: str | None = "AAA",
    ccy: str = "USD",
    *,
    account: str = ACCT,
    revision: int = 1,
    status: str = "effective",
    flags: tuple[str, ...] = (),
    ids=(),
    ikind=None,
) -> Evidence:
    """An activity evidence record (csv sources are already-approved facts)."""
    return Evidence.build(
        fact_key=f"{source}:{key}",
        source_kind=source,
        resource="activities",
        account_id=account,
        effective_date=day,
        kind=kind,
        instrument=None if symbol is None else inst(symbol, ikind, ids),
        quantity=amt(qty),
        cash=amt(cash),
        currency=ccy,
        revision=revision,
        status=status,
        approved=source != "snaptrade",
        flags=flags,
    )


def pos(
    source: str,
    key: str,
    symbol: str = "AAA",
    qty: str | None = "10",
    value: str | None = "1000.00",
    *,
    day: date = D0,
    account: str = ACCT,
    ccy: str = "USD",
    ids=(),
    ikind=None,
    cash_equivalent=None,
    flags: tuple[str, ...] = (),
) -> Evidence:
    """A position evidence record."""
    return Evidence.build(
        fact_key=f"{source}:pos:{key}",
        source_kind=source,
        resource="positions",
        account_id=account,
        effective_date=day,
        kind="position",
        instrument=inst(symbol, ikind, ids),
        quantity=amt(qty),
        cash=amt(value),
        currency=ccy,
        approved=source != "snaptrade",
        flags=flags,
        cash_equivalent=cash_equivalent,
    )


def snap(
    source: str,
    positions,
    *,
    day: date = D0,
    account: str = ACCT,
    complete: bool = True,
    account_value: str | None = None,
    ccy: str = "USD",
) -> SnapshotEvidence:
    """A positions snapshot."""
    return SnapshotEvidence.build(
        source_kind=source,
        account_id=account,
        as_of=day,
        complete=complete,
        positions=tuple(positions),
        account_value=amt(account_value),
        currency=ccy,
        approved=source != "snaptrade",
    )


def table(cutover: date | None = None, accounts=(ACCT, OTHER), overrides=()):
    """Default precedence table, optionally with an owner-approved cutover."""
    cuts = []
    if cutover is not None:
        for resource in ("positions", "balances", "activities"):
            cuts.append(Cutover(ACCT, resource, cutover, decision_id="dec-cutover"))
    return build_precedence_table(accounts, cutovers=cuts, overrides=overrides)
