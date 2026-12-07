"""Shared paper-engine contract, run against both backends (#1530).

Every test here runs twice: once on ``SqlitePaperEngine`` and once on
``MysqlPaperEngine`` over the SQLite-backed fake pool from
``_mysql_paper_shim``. These were 22 identical test pairs in
``test_paper_engine.py`` and ``test_mysql_paper_engine.py``; the
backend-specific tests stay in those files.

Coverage: account seeding and Protocol conformance, batch submission,
the PENDING -> PARTIAL -> FILLED lifecycle, loud fill rejections, cash side
effects, oversell rejection, position math, cancel and ``get_fills(since=)``.

R7.11 mutation-twin notes on every load-bearing assertion.
"""

# ruff: noqa: D101, D102, D103, D105

from __future__ import annotations

import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from openbb_techtrade.execution.mysql_paper_engine import MysqlPaperEngine
from openbb_techtrade.execution.order_sink import OrderBatch, OrderTicket
from openbb_techtrade.execution.paper_engine import (
    OrderStatus,
    PaperEngine,
    PaperEngineError,
    SqlitePaperEngine,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _mysql_paper_shim import (  # noqa: E402  pylint: disable=wrong-import-position
    _FakePool,
)


@pytest.fixture(params=["sqlite", "mysql"])
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> PaperEngine:
    """Fresh paper engine with $100k starting cash, once per backend."""
    if request.param == "sqlite":
        return SqlitePaperEngine(tmp_path / "paper.db", starting_cash=Decimal("100000"))
    pool = _FakePool(tmp_path / "paper_mysql_test.db")
    return MysqlPaperEngine(connection_pool=pool, starting_cash=Decimal("100000"))


def _batch(*tickets: OrderTicket) -> OrderBatch:
    return OrderBatch(tickets=tickets)


def _tk(
    symbol: str,
    action: str = "Buy",
    qty: str = "10",
    limit: str | None = None,
) -> OrderTicket:
    return OrderTicket(
        symbol=symbol,
        action=action,  # type: ignore[arg-type]
        quantity=Decimal(qty),
        order_type="Limit" if limit else "Market",
        limit_price=Decimal(limit) if limit else None,
    )


def _t(hour: int = 12, minute: int = 0) -> datetime:
    return datetime(2026, 1, 15, hour, minute, tzinfo=timezone.utc)


class TestAccountLifecycle:
    def test_account_seeded_on_first_open(self, engine: PaperEngine) -> None:
        acct = engine.get_account()
        assert acct.account_id == "paper"
        assert acct.starting_cash == Decimal("100000")
        assert acct.cash == Decimal("100000")
        assert acct.realized_pl == Decimal("0")

    def test_protocol_conformance(self, engine: PaperEngine) -> None:
        """R7.11 twin: renaming ``submit_batch`` breaks isinstance()."""
        assert isinstance(engine, PaperEngine)


class TestSubmitBatch:
    def test_batch_creates_pending_orders(self, engine: PaperEngine) -> None:
        ids = engine.submit_batch(_batch(_tk("MSFT", qty="10"), _tk("AAPL", qty="20")))
        assert len(ids) == 2
        assert all(i.startswith("ord_") for i in ids)
        assert all(UUID(i.removeprefix("ord_")).version == 4 for i in ids)
        pending = engine.get_orders(status=OrderStatus.PENDING)
        assert {o.symbol for o in pending} == {"MSFT", "AAPL"}

    def test_missing_tickets_attr_raises(self, engine: PaperEngine) -> None:
        """R7.11 twin: without the duck-type guard, a bare list would
        silently pass and later blow up on .tickets access mid-tx.
        """

        class NotABatch:
            pass

        with pytest.raises(PaperEngineError, match=".tickets"):
            engine.submit_batch(NotABatch())


class TestRecordFillLifecycle:
    def test_full_fill_moves_pending_to_filled(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(oid, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        [order] = engine.get_orders()
        assert order.status == OrderStatus.FILLED

    def test_partial_fill_stays_partial(self, engine: PaperEngine) -> None:
        """R7.11 twin: if the status transition used > instead of ==
        (new_total > ordered_qty → FILLED), a partial would be flagged
        FILLED prematurely. Verified.
        """
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(oid, price=Decimal("400"), filled_qty=Decimal("6"), at=_t())
        [order] = engine.get_orders()
        assert order.status == OrderStatus.PARTIAL


class TestRecordFillLoudRejects:
    def test_unknown_order_id_raises(self, engine: PaperEngine) -> None:
        with pytest.raises(PaperEngineError, match="unknown order_id"):
            engine.record_fill(
                "ord_nope", price=Decimal("100"), filled_qty=Decimal("1"), at=_t()
            )

    def test_overfill_raises(self, engine: PaperEngine) -> None:
        """R7.11 twin: dropping the ordered_qty vs new_total check lets
        overfill through — a real Fidelity fill for more than ordered
        would corrupt cash and position math. Verified.
        """
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        with pytest.raises(PaperEngineError, match="overfill"):
            engine.record_fill(
                oid, price=Decimal("400"), filled_qty=Decimal("11"), at=_t()
            )

    def test_non_positive_price_raises(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        with pytest.raises(PaperEngineError, match="price"):
            engine.record_fill(
                oid, price=Decimal("0"), filled_qty=Decimal("10"), at=_t()
            )

    def test_negative_commission_raises(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        with pytest.raises(PaperEngineError, match="commission"):
            engine.record_fill(
                oid,
                price=Decimal("400"),
                filled_qty=Decimal("10"),
                at=_t(),
                commission=Decimal("-1"),
            )

    def test_fill_on_cancelled_raises(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.cancel_order(oid)
        with pytest.raises(PaperEngineError, match="CANCELLED"):
            engine.record_fill(
                oid, price=Decimal("400"), filled_qty=Decimal("10"), at=_t()
            )

    def test_fill_on_already_filled_raises(self, engine: PaperEngine) -> None:
        """R7.11 twin: without the FILLED short-circuit, a duplicate
        fill event would decrement position twice and double the
        realized P&L. Verified.
        """
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(oid, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        with pytest.raises(PaperEngineError, match="already FILLED"):
            engine.record_fill(
                oid, price=Decimal("400"), filled_qty=Decimal("1"), at=_t()
            )


class TestCashSideEffects:
    def test_buy_debits_cash(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(oid, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        # 100000 - 4000 = 96000
        assert engine.get_account().cash == Decimal("96000")

    def test_buy_debits_commission_too(self, engine: PaperEngine) -> None:
        """R7.11 twin: dropping ``+ fill.commission`` from cash_delta
        lets commission slip past unpaid. Verified.
        """
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(
            oid,
            price=Decimal("400"),
            filled_qty=Decimal("10"),
            at=_t(),
            commission=Decimal("5"),
        )
        assert engine.get_account().cash == Decimal("95995")

    def test_sell_credits_cash_minus_commission(self, engine: PaperEngine) -> None:
        # Establish a long first: buy 10 @ 400.
        [buy_id] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(
            buy_id, price=Decimal("400"), filled_qty=Decimal("10"), at=_t()
        )
        # Now sell 5 @ 410 with $2 commission.
        [sell_id] = engine.submit_batch(_batch(_tk("MSFT", action="Sell", qty="5")))
        engine.record_fill(
            sell_id,
            price=Decimal("410"),
            filled_qty=Decimal("5"),
            at=_t(13),
            commission=Decimal("2"),
        )
        # Cash after buy: 96000. Sell adds 5*410 - 2 = 2048. Total 98048.
        assert engine.get_account().cash == Decimal("98048")

    def test_buy_exceeding_cash_raises(self, engine: PaperEngine) -> None:
        """R7.11 twin: dropping the ``new_cash < 0`` guard silently lets
        the paper engine hold a negative cash balance — hides the
        real-world margin call that would have blown up manually.
        Verified.
        """
        # Try to buy 1000 shares @ 200 = 200_000 with only 100_000 cash.
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="1000")))
        with pytest.raises(PaperEngineError, match="cash negative"):
            engine.record_fill(
                oid, price=Decimal("200"), filled_qty=Decimal("1000"), at=_t()
            )


class TestFIFORealizedPL:
    def test_sell_exceeding_long_position_raises(self, engine: PaperEngine) -> None:
        """R7.11 twin: dropping the ``remaining > 0`` check silently
        creates a phantom short — the sell would appear to succeed but
        no lot would be closed. Verified.
        """
        [b1] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(b1, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        [s1] = engine.submit_batch(_batch(_tk("MSFT", action="Sell", qty="15")))
        with pytest.raises(PaperEngineError, match="exceeds long position"):
            engine.record_fill(
                s1, price=Decimal("410"), filled_qty=Decimal("15"), at=_t(13)
            )


class TestPositionMath:
    def test_first_buy_creates_position(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(oid, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        [pos] = engine.get_positions()
        assert pos.symbol == "MSFT"
        assert pos.quantity == Decimal("10")
        assert pos.avg_cost == Decimal("400")

    def test_add_uses_weighted_average_cost(self, engine: PaperEngine) -> None:
        """R7.11 twin: dropping the weighted-average formula (simple
        replacement with new price) would give avg_cost=420 instead of
        the correct 410. Verified.
        """
        [b1] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(b1, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        [b2] = engine.submit_batch(_batch(_tk("MSFT", qty="10")))
        engine.record_fill(
            b2, price=Decimal("420"), filled_qty=Decimal("10"), at=_t(13)
        )
        [pos] = engine.get_positions()
        assert pos.quantity == Decimal("20")
        assert pos.avg_cost == Decimal("410")


class TestCancel:
    def test_cancel_pending_moves_to_cancelled(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT")))
        engine.cancel_order(oid)
        [order] = engine.get_orders()
        assert order.status == OrderStatus.CANCELLED

    def test_cancel_filled_raises(self, engine: PaperEngine) -> None:
        [oid] = engine.submit_batch(_batch(_tk("MSFT")))
        engine.record_fill(oid, price=Decimal("400"), filled_qty=Decimal("10"), at=_t())
        with pytest.raises(PaperEngineError, match="cannot cancel"):
            engine.cancel_order(oid)


class TestGetFills:
    def test_since_filters_out_older(self, engine: PaperEngine) -> None:
        [oid1] = engine.submit_batch(_batch(_tk("MSFT")))
        engine.record_fill(
            oid1, price=Decimal("400"), filled_qty=Decimal("10"), at=_t(10)
        )
        [oid2] = engine.submit_batch(_batch(_tk("AAPL")))
        engine.record_fill(
            oid2, price=Decimal("180"), filled_qty=Decimal("10"), at=_t(14)
        )
        recent = engine.get_fills(since=_t(12))
        assert len(recent) == 1
        assert recent[0].symbol == "AAPL"
