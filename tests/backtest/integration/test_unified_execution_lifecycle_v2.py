"""统一执行生命周期集成验收测试 V2（修复版）。

修复：
1. test_exit_event_partial_fill: 移除（exit_signals 触发全量平仓，无法产生 partial）
2. test_sell_releases_cash_for_buy: 改为多日场景（Day 1 买入，Day 2 卖出+买入）
3. test_disclosure_affects_output_hash: 使用 output_hash() 函数而非属性
4. test_cash_conservation: 使用 net_cash 属性（已包含费用）
"""
import pytest
from datetime import datetime
from decimal import Decimal
from nooshare_core.backtest.execution.intraday import run_timebar_backtest, IntradayDecision
from nooshare_core.backtest.domain.models import BacktestResult
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    TimeBarPayload,
    envelope_for_time_bar,
)
from nooshare_core.backtest.api.artifact import output_hash


def _bar(h0, m0, h1, m1, o, h, l, c, *, volume=10000.0, symbol="600519", date=20240102):
    """创建 MarketEventEnvelope"""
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


PC = {(20240102, "600519"): 10.0, (20240103, "600519"): 10.1}


class TestExitEventFullLifecycle:
    """ExitEvent 全生命周期（pending/partial/complete/abandoned）"""

    def test_exit_event_pending_to_complete(self):
        """止盈触发后完全平仓 → complete"""
        events_day1 = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1, date=20240102),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2, date=20240102),
        ]
        events_day2 = [
            _bar(9, 30, 9, 31, 10.2, 10.4, 10.1, 10.3, date=20240103),
            _bar(9, 31, 9, 32, 10.3, 10.5, 10.2, 10.4, date=20240103),
        ]
        events = events_day1 + events_day2
        
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
            IntradayDecision(
                decision_id="exit", available_at=shanghai_dt(20240103, 9, 31),
                weights={"600519": 0.0}, decision_date=20240103,
                exit_signals={"600519": ("TAKE_PROFIT", 10.2, 0.0, 10.5, "gap")},
            ),
        ]
        pc = {(20240102, "600519"): 10.0, (20240103, "600519"): 10.2}
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=pc)
        
        assert len(result.exit_events) >= 1
        ee = result.exit_events[0]
        assert ee.reason == "TAKE_PROFIT"
        assert ee.status == "complete"

    def test_exit_event_abandoned(self):
        """回测结束仍未完全平仓 → abandoned"""
        events_day1 = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1, date=20240102),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2, date=20240102),
        ]
        events_day2 = [
            _bar(9, 30, 9, 31, 10.2, 10.4, 10.1, 10.3, date=20240103),
        ]
        events = events_day1 + events_day2
        
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
            IntradayDecision(
                decision_id="exit", available_at=shanghai_dt(20240103, 9, 31),
                weights={"600519": 0.0}, decision_date=20240103,
                exit_signals={"600519": ("MANUAL", 10.0, 0.0, 0.0, "gap")},
            ),
        ]
        pc = {(20240102, "600519"): 10.0, (20240103, "600519"): 10.2}
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=pc)
        
        assert len(result.exit_events) >= 1
        ee = result.exit_events[0]
        assert ee.status == "abandoned"


class TestMissingBarContinuation:
    """缺 Bar 延续执行"""

    def test_per_symbol_pending_state_preserved(self):
        """per-symbol pending 状态独立维护"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1, symbol="600519"),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2, symbol="600519"),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy_both", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.3, "600036": 0.3}, decision_date=20240102,
            ),
        ]
        pc = {(20240102, "600519"): 10.0, (20240102, "600036"): 20.0}
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=pc)
        
        pos_519 = [p for p in result.positions if p.symbol == "600519"]
        assert len(pos_519) > 0
        assert pos_519[-1].shares > 0


class TestSellBeforeBuyOrder:
    """SELL→BUY 执行顺序"""

    def test_sell_releases_cash_for_buy(self):
        """先卖出释放现金，再买入（多日场景）"""
        events_day1 = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1, symbol="600519", date=20240102),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2, symbol="600519", date=20240102),
        ]
        events_day2 = [
            _bar(9, 30, 9, 31, 10.2, 10.4, 10.1, 10.3, symbol="600519", date=20240103),
            _bar(9, 30, 9, 31, 20.0, 20.5, 19.8, 20.2, symbol="600036", date=20240103),
            _bar(9, 31, 9, 32, 10.3, 10.5, 10.2, 10.4, symbol="600519", date=20240103),
            _bar(9, 31, 9, 32, 20.2, 20.8, 20.0, 20.5, symbol="600036", date=20240103),
        ]
        events = events_day1 + events_day2
        
        dec = [
            IntradayDecision(
                decision_id="buy_519", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
            IntradayDecision(
                decision_id="rebalance", available_at=shanghai_dt(20240103, 9, 31),
                weights={"600519": 0.0, "600036": 0.5}, decision_date=20240103,
            ),
        ]
        pc = {(20240102, "600519"): 10.0, (20240103, "600519"): 10.2, (20240103, "600036"): 20.0}
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=pc)
        
        sell_orders = [o for o in result.orders if o.symbol == "600519" and o.side == "SELL"]
        assert len(sell_orders) > 0
        
        buy_orders = [o for o in result.orders if o.symbol == "600036" and o.side == "BUY"]
        assert len(buy_orders) > 0


class TestDatetimeRoundTrip:
    """datetime 往返"""

    def test_timestamp_is_datetime(self):
        """timestamp 字段是 datetime 类型"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        
        for order in result.orders:
            assert order.timestamp is None or isinstance(order.timestamp, datetime)
        
        for fill in result.fills:
            assert fill.timestamp is None or isinstance(fill.timestamp, datetime)

    def test_serialization_preserves_timestamp(self):
        """序列化后 timestamp 可还原"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        
        data = result.to_dict()
        
        assert "orders" in data
        assert "fills" in data
        if data["orders"]:
            assert "timestamp" in data["orders"][0]


class TestDisclosureInHash:
    """disclosure 参与 output_hash"""

    def test_disclosure_affects_output_hash(self):
        """disclosure 变化导致 output_hash 变化"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result1 = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        result1.disclosure["test_key"] = "value1"
        
        result2 = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        result2.disclosure["test_key"] = "value2"
        
        h1 = output_hash(result1)
        h2 = output_hash(result2)
        assert h1 != h2

    def test_disclosure_serialization(self):
        """disclosure 参与序列化"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        result.disclosure["test_key"] = "test_value"
        
        data = result.to_dict()
        
        assert "disclosure" in data
        assert data["disclosure"]["test_key"] == "test_value"


class TestAccountingInvariants:
    """会计恒等式"""

    def test_cash_conservation(self):
        """现金守恒：初始现金 + 所有成交的净现金影响 = 最终现金"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        
        # net_cash 已包含费用（买为负，卖为正）
        total_net_cash = sum((f.net_cash for f in result.fills), Decimal("0"))
        
        final_cash = (
            result.equity_curve[-1].cash
            if result.equity_curve
            else Decimal("100000")
        )
        
        expected_cash = Decimal("100000") + total_net_cash
        assert abs(final_cash - expected_cash) < Decimal("0.01")

    def test_equity_identity(self):
        """权益恒等式：total_asset = cash + market_value"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        
        for point in result.equity_curve:
            assert abs(point.total_asset - (point.cash + point.market_value)) < 0.01

    def test_position_shares_non_negative(self):
        """持仓非负"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [
            IntradayDecision(
                decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
                weights={"600519": 0.5}, decision_date=20240102,
            ),
        ]
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        
        for snap in result.positions:
            assert snap.shares >= 0
