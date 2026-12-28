"""Legacy P0 hand scenario, recomputed with the zero-import oracle only.

No production Runner / SignalDataset / executor is imported here: the original
"runner output == hand arithmetic" comparison was a terminal-value-only check
and moved to the stage-2 differential suite. This file keeps the scenario's
hand-computed numbers as oracle-only expectations.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from tests.backtest.builders.reference_oracle import (
    ZERO,
    ZERO_COSTS,
    PositionExpectation,
    apply_buy,
    apply_sell,
    buy_fill,
    mark_to_market,
    sell_fill,
)

INITIAL_CASH = Decimal("100000")
BUY_DAY = date(2024, 1, 3)
SELL_DAY = date(2024, 1, 5)


def _scenario():
    buy = buy_fill(Decimal("10"), 100, BUY_DAY, ZERO_COSTS)
    sell = sell_fill(Decimal("12"), 100, SELL_DAY, ZERO_COSTS)
    position = apply_buy(PositionExpectation(0, ZERO), buy)
    flat, realized = apply_sell(position, sell)
    cash = INITIAL_CASH + buy.cash_delta + sell.cash_delta
    return buy, sell, flat, realized, cash


def test_legacy_p0_cash_and_equity_are_hand_computable() -> None:
    """Original scenario cash/equity now comes from the oracle, not the runner."""
    buy, sell, flat, realized, cash = _scenario()
    assert buy.cash_delta == Decimal("-1000.000000")
    assert sell.cash_delta == Decimal("1200.000000")
    assert cash == Decimal("100200.000000")
    assert realized == Decimal("200.000000")
    assert flat.shares == 0
    assert mark_to_market(cash, (), INITIAL_CASH).equity == Decimal("100200.000000")


def test_legacy_p0_fill_quantities_are_accounted() -> None:
    """Both lots are accounted for; no fill is fabricated or dropped."""
    buy, sell, flat, realized, cash = _scenario()
    assert buy.shares + sell.shares == 200
    assert flat.realized_pnl == realized
    assert cash - INITIAL_CASH == realized
