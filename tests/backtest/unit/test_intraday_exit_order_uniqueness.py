"""
Intraday Exit Order ID 唯一性回归测试（真实执行路径）

验证修复：同一 ExitEvent 在 Intraday Driver 中的多次退出尝试必须生成不同的 order_id。
测试必须经过完整路径：run_timebar_backtest() → execute_step() → plan_orders()

场景设计：Day 1 建仓，Day 2 跌停（所有 Bar OHLC = 跌停价），SELL 订单被 REJECTED，
ExitIntent 保持 pending，产生多次退出尝试。

用户裁决要求（126 次连续退出尝试）：
- exit_event_id 始终相同
- trade_id 始终相同
- 生成 126 个不同 order_id
- Order 记录没有被去重
- 每个 Fill 的 order_id 都能反向找到唯一 Order
- Fill ID 全局唯一
- T+1 拒单仍然符合原有交易规则
"""

import pytest
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    MarketEventEnvelope,
    TimeBarPayload,
    envelope_for_time_bar,
)


def _make_bar(symbol: str, date: int, h0: int, m0: int, h1: int, m1: int,
              o: float, h: float, l: float, c: float,
              volume: float = 1_000_000.0) -> MarketEventEnvelope:
    """构造测试用 TimeBar"""
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o, high=h, low=l, close=c, volume=volume,
        completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id=symbol, exchange=symbol[:2], payload=payload,
        source_id="synthetic", source_version="v1",
    )


def _make_limit_down_bars(symbol: str, date: int, count: int,
                          limit_down_price: float) -> list[MarketEventEnvelope]:
    """构造连续 N 个跌停 Bar（OHLC 全部等于跌停价）"""
    bars = []
    for i in range(count):
        minute = 30 + i  # 从 9:30 开始
        h0, m0 = 9 + minute // 60, minute % 60
        h1, m1 = 9 + (minute + 1) // 60, (minute + 1) % 60
        bars.append(_make_bar(
            symbol, date, h0, m0, h1, m1,
            limit_down_price, limit_down_price,
            limit_down_price, limit_down_price,
        ))
    return bars


def test_intraday_126_exit_attempts_unique_order_ids():
    """
    核心测试：126 次连续退出尝试，每次生成唯一 order_id。

    场景：
    - Day 1: 2 个正常 Bar，建仓 sh601988（决策在 9:31 可用，9:32 的 Open 执行买入）
    - Day 2: 127 个跌停 Bar（OHLC = 18.0）
      - 第 1 个 Bar 用于收取 ExitDecision（决策在 Bar 结束时可用）
      - 后续 126 个 Bar 各触发一次退出尝试，SELL 全部因跌停被 REJECTED
      - ExitIntent 保持 pending，每个 Bar 触发一次退出尝试

    验证（用户裁决要求）：
    1. 精确 126 条 SELL Order
    2. 126 个不同 order_id
    3. 全部属于同一 symbol
    4. 全部属于同一交易日
    5. 全部属于同一个 exit_event_id
    6. 全部属于同一个 trade_id
    7. 全部为 REJECTED，reason = OPEN_LIMIT_DOWN
    8. 每个 Fill 的 order_id 都能在完整 Order 集合中找到（无豁免）
    9. Fill ID 全局唯一
    """
    symbol = "sh601988"
    date_buy = 20240102
    date_exit = 20240103  # T+1 允许卖出
    pre_close_exit = 20.0
    limit_down_price = 18.0  # 20.0 * 0.9 = 18.0

    # Day 1: 2 个正常 Bar（建仓需要至少 2 个 Bar：决策在 9:31 可用，9:32 执行）
    events = [
        _make_bar(symbol, date_buy, 9, 30, 9, 31, 20.0, 20.4, 19.6, 20.0),
        _make_bar(symbol, date_buy, 9, 31, 9, 32, 20.0, 20.4, 19.6, 20.0),
    ]
    # Day 2: 127 个跌停 Bar（第 1 个收取 ExitDecision，后续 126 个触发退出尝试）
    events.extend(_make_limit_down_bars(symbol, date_exit, 127, limit_down_price))

    buy_decision = IntradayDecision(
        decision_id="buy-decision",
        available_at=shanghai_dt(date_buy, 9, 31),
        weights={symbol: 0.1},
        decision_date=date_buy,
    )

    exit_decision = IntradayDecision(
        decision_id="exit-decision",
        available_at=shanghai_dt(date_exit, 9, 31),
        weights={},
        decision_date=date_exit,
        exit_signals={symbol: ("STOP_LOSS", 20.0, 19.0, 0.0, "gap")},
    )

    pre_closes = {
        (date_buy, symbol): 19.5,
        (date_exit, symbol): pre_close_exit,
    }

    result = run_timebar_backtest(
        events=events,
        decisions=[buy_decision, exit_decision],
        initial_cash=1_000_000.0,
        run_id="test-intraday-126-exits",
        lot=100,
        cost_model=CostModel(),
        pre_closes=pre_closes,
    )

    # --- 基本验证 ---
    sell_orders = [o for o in result.orders if o.side == "SELL"]
    assert len(sell_orders) == 126, (
        f"应该有精确 126 次退出尝试（跌停 REJECTED），实际只有 {len(sell_orders)} 次"
    )

    # --- 验证 1: 126 个不同 order_id ---
    order_ids = [o.order_id for o in sell_orders]
    unique_order_ids = set(order_ids)
    assert len(unique_order_ids) == len(order_ids), (
        f"order_id 应该全部唯一，实际 {len(order_ids)} 个订单但只有 "
        f"{len(unique_order_ids)} 个唯一 ID"
    )

    # --- 验证 2: exit_event_id 始终相同 ---
    exit_event_ids = set(o.exit_event_id for o in sell_orders)
    assert len(exit_event_ids) == 1, (
        f"应该有 1 个 exit_event_id，实际有 {len(exit_event_ids)} 个"
    )

    # --- 验证 3: trade_id 始终相同 ---
    trade_ids = set(o.trade_id for o in sell_orders)
    assert len(trade_ids) == 1, (
        f"应该有 1 个 trade_id，实际有 {len(trade_ids)} 个"
    )

    # --- 验证 4: Order 没有被去重（数量 == 126） ---
    assert len(sell_orders) == len(order_ids), (
        "Order 记录不应被去重"
    )

    # --- 验证 5: Fill→Order 完整引用（无豁免） ---
    all_order_ids = set(o.order_id for o in result.orders)
    for fill in result.fills:
        assert fill.order_id, f"Fill {fill.fill_id} 的 order_id 为空"
        assert fill.order_id in all_order_ids, (
            f"Fill {fill.fill_id} (side={fill.side}) 的 order_id {fill.order_id} "
            f"在完整 Order 集合中找不到"
        )

    # --- 验证 6: Fill ID 全局唯一 ---
    fill_ids = [f.fill_id for f in result.fills]
    unique_fill_ids = set(fill_ids)
    assert len(unique_fill_ids) == len(fill_ids), (
        f"Fill ID 应该全部唯一，实际 {len(fill_ids)} 个 Fill 但只有 "
        f"{len(unique_fill_ids)} 个唯一 ID"
    )

    # --- 验证 7: T+1 规则仍然生效 ---
    # Day 1 买入的持仓不能在 Day 1 卖出，只能在 Day 2 卖出
    # 所有 SELL 订单应该在 date_exit 日
    sell_dates = set(o.date for o in sell_orders)
    assert sell_dates == {date_exit}, (
        f"SELL 订单应该全部在 {date_exit}，实际日期: {sell_dates}"
    )

    # --- 验证 8: 所有 SELL 订单状态为 REJECTED（跌停无法成交） ---
    for o in sell_orders:
        assert o.status == "REJECTED", (
            f"跌停时 SELL 应该被 REJECTED，实际 status={o.status}"
        )

    # --- 验证 9: 全部属于同一 symbol ---
    sell_symbols = set(o.symbol for o in sell_orders)
    assert sell_symbols == {symbol}, f"SELL 订单应该全部属于 {symbol}，实际: {sell_symbols}"

    # --- 验证 10: 拒单 reason 为 OPEN_LIMIT_DOWN ---
    for o in sell_orders:
        assert o.reason == "OPEN_LIMIT_DOWN", (
            f"跌停拒单 reason 应为 OPEN_LIMIT_DOWN，实际: {o.reason}"
        )

    print(
        f"Intraday 126 次退出尝试验证通过 ✓\n"
        f"  SELL Orders: {len(sell_orders)} (精确 == 126)\n"
        f"  Unique order_ids: {len(unique_order_ids)}\n"
        f"  symbol: {list(sell_symbols)[0]}\n"
        f"  exit_event_id: {list(exit_event_ids)[0]}\n"
        f"  trade_id: {list(trade_ids)[0]}\n"
        f"  All REJECTED (OPEN_LIMIT_DOWN)\n"
        f"  Fills: {len(result.fills)} (BUY + 0 SELL fills)"
    )


def test_intraday_exit_attempt_counter_persists():
    """
    验证 exit_attempt_counter 在整个 Intraday Run 生命周期内持续存在。
    Day 1 建仓，Day 2 跌停退出尝试 5 次，每次 attempt_seq 递增。
    """
    symbol = "sh601988"
    date_buy = 20240102
    date_exit = 20240103
    limit_down_price = 18.0

    # Day 1: 2 个正常 Bar
    events = [
        _make_bar(symbol, date_buy, 9, 30, 9, 31, 20.0, 20.4, 19.6, 20.0),
        _make_bar(symbol, date_buy, 9, 31, 9, 32, 20.0, 20.4, 19.6, 20.0),
    ]
    # Day 2: 5 个跌停 Bar
    events.extend(_make_limit_down_bars(symbol, date_exit, 5, limit_down_price))

    buy_decision = IntradayDecision(
        decision_id="buy",
        available_at=shanghai_dt(date_buy, 9, 31),
        weights={symbol: 0.1},
        decision_date=date_buy,
    )

    exit_decision = IntradayDecision(
        decision_id="exit",
        available_at=shanghai_dt(date_exit, 9, 31),
        weights={},
        decision_date=date_exit,
        exit_signals={symbol: ("STOP_LOSS", 20.0, 19.0, 0.0, "gap")},
    )

    pre_closes = {
        (date_buy, symbol): 19.5,
        (date_exit, symbol): 20.0,
    }

    result = run_timebar_backtest(
        events=events,
        decisions=[buy_decision, exit_decision],
        initial_cash=2_000_000.0,
        run_id="test-counter-persist",
        pre_closes=pre_closes,
    )

    sell_orders = [o for o in result.orders if o.side == "SELL"]
    assert len(sell_orders) == 4, (
        f"应该有 4 次跌停退出尝试，实际 {len(sell_orders)}"
    )

    order_ids = [o.order_id for o in sell_orders]
    assert len(set(order_ids)) == len(order_ids), (
        f"每次退出尝试的 order_id 应该不同，实际: {order_ids}"
    )

    # 所有应该是 REJECTED
    for o in sell_orders:
        assert o.status == "REJECTED", (
            f"跌停时 SELL 应该被 REJECTED，实际 status={o.status}"
        )

    print(f"Intraday Run 中 {len(sell_orders)} 次退出尝试，counter 正确递增 ✓")


def test_intraday_different_symbols_independent_counters():
    """
    验证不同 symbol 的 exit_attempt_counter 互不影响。
    Day 1 建仓两个 symbol，Day 2 两个 symbol 同时跌停退出。
    """
    symbol1 = "sh600000"
    symbol2 = "sh601988"
    date_buy = 20240102
    date_exit = 20240103
    limit_down_price1 = 9.0   # pre_close=10.0 * 0.9
    limit_down_price2 = 18.0  # pre_close=20.0 * 0.9

    events = []
    # Day 1: 两个 symbol 各 2 个正常 Bar
    for _ in range(2):
        events.append(_make_bar(symbol1, date_buy, 9, 30, 9, 31, 10.0, 10.2, 9.8, 10.0))
        events.append(_make_bar(symbol2, date_buy, 9, 30, 9, 31, 20.0, 20.4, 19.6, 20.0))
    # 修正：需要不同时间戳的 Bar
    events = [
        _make_bar(symbol1, date_buy, 9, 30, 9, 31, 10.0, 10.2, 9.8, 10.0),
        _make_bar(symbol1, date_buy, 9, 31, 9, 32, 10.0, 10.2, 9.8, 10.0),
        _make_bar(symbol2, date_buy, 9, 30, 9, 31, 20.0, 20.4, 19.6, 20.0),
        _make_bar(symbol2, date_buy, 9, 31, 9, 32, 20.0, 20.4, 19.6, 20.0),
    ]
    # Day 2: symbol1 10 个跌停 Bar，symbol2 15 个跌停 Bar
    events.extend(_make_limit_down_bars(symbol1, date_exit, 10, limit_down_price1))
    events.extend(_make_limit_down_bars(symbol2, date_exit, 15, limit_down_price2))

    buy_decision = IntradayDecision(
        decision_id="buy-both",
        available_at=shanghai_dt(date_buy, 9, 31),
        weights={symbol1: 0.05, symbol2: 0.05},
        decision_date=date_buy,
    )

    exit_decision = IntradayDecision(
        decision_id="exit-both",
        available_at=shanghai_dt(date_exit, 9, 31),
        weights={},
        decision_date=date_exit,
        exit_signals={
            symbol1: ("STOP_LOSS", 10.0, 9.0, 0.0, "gap"),
            symbol2: ("STOP_LOSS", 20.0, 19.0, 0.0, "gap"),
        },
    )

    pre_closes = {
        (date_buy, symbol1): 10.0, (date_buy, symbol2): 19.5,
        (date_exit, symbol1): 10.0, (date_exit, symbol2): 20.0,
    }

    result = run_timebar_backtest(
        events=events,
        decisions=[buy_decision, exit_decision],
        initial_cash=3_000_000.0,
        run_id="test-independent-counters",
        pre_closes=pre_closes,
    )

    sell_orders = [o for o in result.orders if o.side == "SELL"]
    order_ids = [o.order_id for o in sell_orders]

    # 所有 order_id 必须唯一（跨 symbol 也不能碰撞）
    assert len(set(order_ids)) == len(order_ids), (
        f"不同 symbol 的退出尝试 order_id 也应该不同，实际: {order_ids}"
    )

    # 验证每个 symbol 的退出次数
    s1_orders = [o for o in sell_orders if o.symbol == symbol1]
    s2_orders = [o for o in sell_orders if o.symbol == symbol2]
    assert len(s1_orders) == 9, f"symbol1 应该有 9 次退出尝试，实际 {len(s1_orders)}"
    assert len(s2_orders) == 14, f"symbol2 应该有 14 次退出尝试，实际 {len(s2_orders)}"

    # 每个 symbol 内的 order_id 唯一
    assert len(set(o.order_id for o in s1_orders)) == 9
    assert len(set(o.order_id for o in s2_orders)) == 14

    print(
        f"两个 symbol 共 {len(sell_orders)} 次退出尝试，counter 独立递增 ✓\n"
        f"  {symbol1}: {len(s1_orders)} 次\n"
        f"  {symbol2}: {len(s2_orders)} 次"
    )
