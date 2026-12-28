"""
Exit Order ID 唯一性回归测试

验证修复：同一 ExitEvent 的多次退出尝试必须生成不同的 order_id。
用户裁决要求：同一证券、同一交易日、同一 ExitEvent，连续 126 次退出尝试，
断言 order_id 有 126 个不同值。
"""

import pytest
from datetime import datetime
from nooshare_core.backtest.domain.models import Bar, Fill
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.execution.execution import ExecutionConfig, plan_orders
from nooshare_core.backtest.domain.rules import RuleSet
from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.execution.kernel import TargetPortfolio


def _bar(date: int, symbol: str, price: float) -> Bar:
    """构造测试用 Bar"""
    return Bar(
        date=date,
        symbol=symbol,
        open=price,
        high=price * 1.02,
        low=price * 0.98,
        close=price,
        volume=1_000_000.0,
        ret=None,
        is_suspended=False,
        is_limit_up=False,
        is_limit_down=False,
        is_st=False,
        canonical_id=symbol[2:],
        exchange=symbol[:2],
    )


def _setup_portfolio_with_position(symbol: str, shares: int, entry_price: float) -> Portfolio:
    """建立持仓的辅助函数"""
    portfolio = Portfolio(cash=1_000_000.0)
    
    # 创建 BUY Fill 建立持仓
    buy_fill = Fill(
        date=20240101,
        symbol=symbol,
        side="BUY",
        shares=shares,
        price=entry_price,
        commission=10.0,
        stamp_duty=0.0,
        transfer_fee=5.0,
        slippage=0.0,
        fill_id="test-buy-fill",
        order_id="test-buy-order",
        trade_id="test-trade",
    )
    portfolio.apply_fill(buy_fill)
    
    return portfolio


def test_exit_event_126_retries_unique_order_ids():
    """同一 ExitEvent 连续 126 次退出尝试，每次 order_id 必须唯一。"""
    symbol = "sz002354"
    date = 20240105
    
    # 建立持仓
    portfolio = _setup_portfolio_with_position(symbol, 1000, 10.0)
    
    # 构造行情
    bars = {symbol: _bar(date, symbol, 10.0)}
    
    # 构造 ExitIntent（模拟 pending_exits 字典）
    exit_event_id = "test-exit-event-126-retries"
    trade_id = "test-trade"
    
    # 模拟 126 次退出尝试
    all_orders = []
    for attempt_seq in range(126):
        pending_exits = {
            symbol: {
                "exit_event_id": exit_event_id,
                "reason": "STOP_LOSS",
                "trigger_type": "gap",
                "trigger_price": 9.5,
                "attempt_seq": attempt_seq,
            }
        }
        
        target = TargetPortfolio(decision_date=date, weights={})
        
        orders = plan_orders(
            target=target,
            portfolio=portfolio,
            bars=bars,
            total_asset=1_000_000.0,
            cfg=ExecutionConfig(),
            exec_date=date,
            run_id="test-run-126",
            pending_exits=pending_exits,
            trade_ids={symbol: trade_id},
        )
        
        all_orders.extend(orders)
    
    # 断言：126 个不同 order_id
    order_ids = [o.order_id for o in all_orders]
    unique_order_ids = set(order_ids)
    assert len(unique_order_ids) == 126, f"Expected 126 unique order_ids, got {len(unique_order_ids)}"
    
    # 断言：所有 Order 的 exit_event_id 一致
    exit_event_ids = set(o.exit_event_id for o in all_orders)
    assert len(exit_event_ids) == 1, f"Expected 1 exit_event_id, got {len(exit_event_ids)}"
    assert exit_event_ids.pop() == exit_event_id
    
    # 断言：所有 Order 的 trade_id 一致
    trade_ids = set(o.trade_id for o in all_orders)
    assert len(trade_ids) == 1, f"Expected 1 trade_id, got {len(trade_ids)}"
    assert trade_ids.pop() == trade_id


def test_exit_attempt_counter_increments_correctly():
    """exit_attempt_counter 每次调用递增，生成的 order_id 不同。"""
    symbol = "sh601988"
    date = 20240105
    
    portfolio = _setup_portfolio_with_position(symbol, 2000, 20.0)
    bars = {symbol: _bar(date, symbol, 20.0)}
    
    order_ids = []
    for attempt_seq in range(5):
        pending_exits = {
            symbol: {
                "exit_event_id": "test-exit-counter",
                "reason": "TAKE_PROFIT",
                "trigger_type": "gap",
                "trigger_price": 22.0,
                "attempt_seq": attempt_seq,
            }
        }
        
        target = TargetPortfolio(decision_date=date, weights={})
        
        orders = plan_orders(
            target=target,
            portfolio=portfolio,
            bars=bars,
            total_asset=2_000_000.0,
            cfg=ExecutionConfig(),
            exec_date=date,
            run_id="test-counter-run",
            pending_exits=pending_exits,
            trade_ids={symbol: "test-trade"},
        )
        
        order_ids.extend([o.order_id for o in orders])
    
    # 断言：5 个不同 order_id
    assert len(set(order_ids)) == 5, f"Expected 5 unique order_ids, got {len(set(order_ids))}"


def test_different_symbols_independent_counters():
    """不同 symbol 的 attempt_seq 独立，order_id 不冲突。"""
    symbol1 = "sz000001"
    symbol2 = "sh600000"
    date = 20240105
    
    portfolio = Portfolio(cash=3_000_000.0)
    
    # 为两个 symbol 建立持仓
    for symbol, shares, price in [(symbol1, 1000, 10.0), (symbol2, 1500, 15.0)]:
        buy_fill = Fill(
            date=20240101,
            symbol=symbol,
            side="BUY",
            shares=shares,
            price=price,
            commission=10.0,
            stamp_duty=0.0,
            transfer_fee=5.0,
            slippage=0.0,
            fill_id=f"test-buy-fill-{symbol}",
            order_id=f"test-buy-order-{symbol}",
            trade_id=f"test-trade-{symbol}",
        )
        portfolio.apply_fill(buy_fill)
    
    bars = {
        symbol1: _bar(date, symbol1, 10.0),
        symbol2: _bar(date, symbol2, 15.0),
    }
    
    order_ids = []
    for attempt_seq in range(3):
        pending_exits = {
            symbol1: {
                "exit_event_id": "exit-1",
                "reason": "STOP_LOSS",
                "trigger_type": "gap",
                "trigger_price": 9.0,
                "attempt_seq": attempt_seq,
            },
            symbol2: {
                "exit_event_id": "exit-2",
                "reason": "TAKE_PROFIT",
                "trigger_type": "gap",
                "trigger_price": 18.0,
                "attempt_seq": attempt_seq,
            },
        }
        
        target = TargetPortfolio(decision_date=date, weights={})
        
        orders = plan_orders(
            target=target,
            portfolio=portfolio,
            bars=bars,
            total_asset=3_000_000.0,
            cfg=ExecutionConfig(),
            exec_date=date,
            run_id="test-independent",
            pending_exits=pending_exits,
            trade_ids={symbol1: "trade-1", symbol2: "trade-2"},
        )
        
        order_ids.extend([o.order_id for o in orders])
    
    # 断言：6 个不同 order_id（3 轮 × 2 symbol）
    assert len(set(order_ids)) == 6, f"Expected 6 unique order_ids, got {len(set(order_ids))}"
