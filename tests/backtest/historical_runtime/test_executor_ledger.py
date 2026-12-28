"""Executor + Ledger: cash/position accounting, guards, Decimal precision."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.executor import FIXED_LOT_QUANTITY, PortfolioExecutor
from nooshare_core.backtest.historical_runtime.ledger import PortfolioLedger
from nooshare_core.backtest.historical_runtime.models import (
    Bar,
    Fill,
    OrderSide,
    OrderStatus,
    Signal,
    SignalAction,
)

RUN = "btrun-1"
LISTING = "000001.SZ"


def _bar(d, open_, close) -> Bar:
    return Bar(
        listing_id=LISTING,
        trade_date=d,
        open=Decimal(open_),
        high=Decimal(open_) + 1,
        low=Decimal(open_) - 1,
        close=Decimal(close),
        volume=1000,
    )


def _sig(action, d=date(2024, 1, 2), listing=LISTING) -> Signal:
    return Signal(
        strategy_run_id="srun-1",
        listing_id=listing,
        signal_date=d,
        action=action,
    )


def test_ledger_cash_invariant_initial_only():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    assert ledger.current_cash == Decimal("100000")
    assert len(ledger.cash_entries) == 1
    assert ledger.cash_entries[0].reference_type == "initial"


def test_buy_then_sell_accounting():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    buy = Fill(
        fill_id="f1", order_id="o1", listing_id=LISTING, side=OrderSide.BUY,
        quantity=100, price=Decimal("10"), fill_date=date(2024, 1, 3),
    )
    ledger.apply_fill(buy)
    assert ledger.current_cash == Decimal("99000")
    assert ledger.positions[LISTING].quantity == 100
    assert ledger.positions[LISTING].average_cost == Decimal("10")

    sell = Fill(
        fill_id="f2", order_id="o2", listing_id=LISTING, side=OrderSide.SELL,
        quantity=100, price=Decimal("12"), fill_date=date(2024, 1, 5),
    )
    ledger.apply_fill(sell)
    assert ledger.current_cash == Decimal("100200")
    assert LISTING not in ledger.positions  # closed to zero
    # cash == sum(entries) invariant
    assert ledger.current_cash == sum(e.amount for e in ledger.cash_entries)


def test_sell_without_position_raises():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    sell = Fill(
        fill_id="f1", order_id="o1", listing_id=LISTING, side=OrderSide.SELL,
        quantity=100, price=Decimal("12"), fill_date=date(2024, 1, 5),
    )
    with pytest.raises(ValueError):
        ledger.apply_fill(sell)


def test_executor_entry_fills_at_next_open():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    ex = PortfolioExecutor(ledger=ledger, backtest_run_id=RUN)
    res = ex.execute_signal(_sig(SignalAction.ENTRY), _bar(date(2024, 1, 3), "10", "10.5"))
    assert res is not None
    assert res.order.side == OrderSide.BUY
    assert res.order.quantity == FIXED_LOT_QUANTITY == 100
    assert res.order.status == OrderStatus.FILLED
    assert res.order.order_date == date(2024, 1, 2)      # decision day
    assert res.order.eligible_date == date(2024, 1, 3)   # next trading day
    assert res.fill.price == Decimal("10")               # next-day OPEN
    assert ledger.current_cash == Decimal("99000")


def test_executor_rejects_insufficient_cash():
    ledger = PortfolioLedger(RUN, Decimal("500"), date(2024, 1, 2))  # < 100*10
    ex = PortfolioExecutor(ledger=ledger, backtest_run_id=RUN)
    res = ex.execute_signal(_sig(SignalAction.ENTRY), _bar(date(2024, 1, 3), "10", "10.5"))
    assert res is None
    assert ex.rejected and ex.rejected[0][1] == "insufficient_cash"
    assert ledger.current_cash == Decimal("500")


def test_executor_rejects_exit_without_position():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    ex = PortfolioExecutor(ledger=ledger, backtest_run_id=RUN)
    res = ex.execute_signal(_sig(SignalAction.EXIT), _bar(date(2024, 1, 3), "10", "10.5"))
    assert res is None
    assert ex.rejected[0][1] == "insufficient_position"


def test_executor_hold_is_noop():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    ex = PortfolioExecutor(ledger=ledger, backtest_run_id=RUN)
    assert ex.execute_signal(_sig(SignalAction.HOLD), _bar(date(2024, 1, 3), "10", "10.5")) is None
    assert ex.orders == []


def test_executor_rejects_listing_mismatch():
    ledger = PortfolioLedger(RUN, Decimal("100000"), date(2024, 1, 2))
    ex = PortfolioExecutor(ledger=ledger, backtest_run_id=RUN)
    other_bar = _bar(date(2024, 1, 3), "10", "10.5")
    res = ex.execute_signal(_sig(SignalAction.ENTRY, listing="OTHER"), other_bar)
    assert res is None
    assert ex.rejected[0][1] == "listing_mismatch"
