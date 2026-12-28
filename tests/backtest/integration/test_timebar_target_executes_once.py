"""TimeBar 目标只执行一次，不因后续 Bar 重复下单。"""
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest
from nooshare_core.backtest.market_data.marketdata import (
    Completeness, TimeBarPayload, envelope_for_time_bar,
)

PC = {(20240102, "600519"): 10.0}


def _bar(h0, m0, h1, m1, o, h, l, c, *, volume=10000.0, symbol="600519", date=20240102):
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o, high=h, low=l, close=c, volume=volume,
        completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id=symbol, exchange="sh", payload=payload,
        source_id="synthetic", source_version="v1",
    )


def test_target_executed_only_once_across_subsequent_bars():
    """一个决策、多个后续 Bar，目标只产生一次 BUY，不重复下单。"""
    events = [
        _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
        _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        _bar(9, 32, 9, 33, 10.2, 10.4, 10.1, 10.3),
        _bar(9, 33, 9, 34, 10.3, 10.5, 10.2, 10.4),
    ]
    dec = [IntradayDecision(
        decision_id="d1", available_at=shanghai_dt(20240102, 9, 31),
        weights={"600519": 0.5}, decision_date=20240102,
    )]

    result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)

    buy_orders = [o for o in result.orders if o.side == "BUY"]
    assert len(buy_orders) == 1, f"目标应只执行一次, got {len(buy_orders)} BUY orders"
    # 无重复成交
    buy_fills = [f for f in result.fills if f.side == "BUY"]
    assert len(buy_fills) == 1, f"目标应只成交一次, got {len(buy_fills)} BUY fills"
