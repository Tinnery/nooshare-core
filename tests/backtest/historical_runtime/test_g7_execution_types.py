"""G7.3 — Daily and Interval-Bar share Decimal execution facts.

The two drivers advance time differently but both call
``execution.kernel.execute_step`` with the same Portfolio, Order/Fill and
CostModel. An equivalent execution open must therefore produce the same Decimal
fill values, not two parallel float paths.
"""

from __future__ import annotations

from decimal import Decimal

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio
from nooshare_core.backtest.execution.engine import EngineConfig, run
from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    TimeBarPayload,
    envelope_for_time_bar,
)

SYMBOL = "600519"
D1, D2 = 20240102, 20240103


def _daily_bar(day: int, price: Decimal) -> Bar:
    return Bar(
        date=day,
        symbol=SYMBOL,
        open=price,
        high=price,
        low=price,
        close=price,
        pre_close=price,
        volume=10000,
    )


def _interval_bar(hour: int, minute: int, price: Decimal):
    payload = TimeBarPayload(
        interval_start=shanghai_dt(D1, hour, minute),
        interval_end=shanghai_dt(D1, hour, minute + 1),
        open=price,
        high=price,
        low=price,
        close=price,
        volume=10000,
        completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{hour}{minute:02d}",
        symbol_id=SYMBOL,
        exchange="sh",
        payload=payload,
        source_id="synthetic",
        source_version="v1",
    )


def test_equivalent_daily_and_interval_fills_are_decimal_and_equal() -> None:
    daily = run(
        {
            D1: {SYMBOL: _daily_bar(D1, Decimal("10"))},
            D2: {SYMBOL: _daily_bar(D2, Decimal("10"))},
        },
        {D1: TargetPortfolio(decision_date=D1, weights={SYMBOL: 0.1})},
        EngineConfig(run_id="g7-daily", initial_cash=Decimal("100000")),
    )
    interval = run_timebar_backtest(
        [
            _interval_bar(9, 30, Decimal("10")),
            _interval_bar(9, 31, Decimal("10")),
        ],
        [
            IntradayDecision(
                decision_id="g7-interval",
                available_at=shanghai_dt(D1, 9, 31),
                weights={SYMBOL: 0.1},
                decision_date=D1,
            )
        ],
        initial_cash=Decimal("100000"),
        pre_closes={(D1, SYMBOL): Decimal("10")},
        cost_model=CostModel(),
    )

    assert len(daily.fills) == len(interval.fills) == 1
    daily_fill, interval_fill = daily.fills[0], interval.fills[0]
    for fill in (daily_fill, interval_fill):
        assert isinstance(fill.price, Decimal)
        assert isinstance(fill.commission, Decimal)
        assert isinstance(fill.net_cash, Decimal)
        assert isinstance(fill.total_cost, Decimal)

    assert daily_fill.price == interval_fill.price == Decimal("10.005")
    assert daily_fill.commission == interval_fill.commission
    assert daily_fill.net_cash == interval_fill.net_cash
    assert daily_fill.shares == interval_fill.shares

    assert all(isinstance(p.cash, Decimal) for p in daily.equity_curve)
    assert all(isinstance(p.cash, Decimal) for p in interval.equity_curve)
    assert all(isinstance(e.cash_delta, Decimal) for e in daily.ledger)
    assert all(isinstance(e.cash_delta, Decimal) for e in interval.ledger)
    assert [t.net_pnl for t in daily.trades] == [t.net_pnl for t in interval.trades]
