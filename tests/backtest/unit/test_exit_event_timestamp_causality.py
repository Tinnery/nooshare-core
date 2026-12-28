"""退出订单时间因果与 timestamp 贯通。

针对 Review Thread OIID 的三个具体漏洞：
1. exit-only 决策（weights={}）绕过时间门禁；
2. pending_target 消费后遗留 ExitIntent 绕过门禁；
3. 用时间组第一根 Bar 代替所有证券自己的 Bar 开始时间。

每项断言 Order / Fill / ExitEvent 的真实 timestamp 与关联，
而非仅断言最终状态。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    TimeBarPayload,
    envelope_for_time_bar,
)


def _bar(date, h0, m0, h1, m1, *, symbol="600519", o=10.0, c=10.1):
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o, high=max(o, c) + 0.2, low=min(o, c) - 0.1, close=c,
        volume=10000.0, completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id=symbol, exchange="sh", payload=payload,
        source_id="p13", source_version="v1",
        available_at=shanghai_dt(date, h1, m1),
    )


class TestExitOnlyCausality:
    """exit-only 决策（weights={}）必须遵守时间因果。"""

    def test_late_exit_only_waits_until_next_eligible_bar(self):
        """09:31:30 收到 exit-only 决策：
        - 09:31-09:32 Bar（start=09:31）不允许执行退出
        - 09:32-09:33 Bar（start=09:32）才允许执行
        """
        events = [
            _bar(20240102, 9, 30, 9, 31),          # 建仓用
            _bar(20240102, 9, 31, 9, 32),
            _bar(20240103, 9, 30, 9, 31),          # 退出日：start 09:30/09:31 < 09:31:30
            _bar(20240103, 9, 31, 9, 32),          # start 09:31 < 09:31:30
            _bar(20240103, 9, 32, 9, 33),          # start 09:32 >= 09:31:30 ✓
        ]
        dec = [
            IntradayDecision("buy", shanghai_dt(20240102, 9, 31),
                             {"600519": 0.5}, 20240102),
            IntradayDecision("exit", shanghai_dt(20240103, 9, 31).replace(second=30),
                             {}, 20240103,  # exit-only: weights={}
                             exit_signals={"600519": ("MANUAL", 10.0, 0.0, 0.0, "gap")}),
        ]
        result = run_timebar_backtest(
            events, dec, initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.2},
        )
        # 退出 SELL 成交必须发生在 09:32-09:33 Bar（timestamp=interval_end=09:33）
        exit_fills = [f for f in result.fills
                      if f.symbol == "600519" and f.side == "SELL" and f.exit_event_id]
        assert exit_fills, "迟到 exit-only 必须最终成交，不能永久丢失"
        expected_ts = shanghai_dt(20240103, 9, 33)
        assert all(f.timestamp == expected_ts for f in exit_fills), (
            f"退出成交不得早于 09:32 开始的 Bar；实际 {[f.timestamp for f in exit_fills]}"
        )
        # Order / Fill / ExitEvent 关联与 timestamp
        exit_orders = [o for o in result.orders if o.exit_event_id]
        assert exit_orders and all(o.timestamp == expected_ts for o in exit_orders)
        assert len(result.exit_events) == 1
        ee = result.exit_events[0]
        assert ee.status == "complete"
        assert ee.timestamp == shanghai_dt(20240103, 9, 31).replace(second=30), (
            "ExitEvent.timestamp 必须是退出决策触发时间，而非成交时间"
        )
        assert all(f.exit_event_id == ee.exit_event_id for f in exit_fills)
        assert all(o.exit_event_id == ee.exit_event_id for o in exit_orders)

    def test_no_fill_on_early_bars_for_late_exit(self):
        """迟到 exit-only 在 09:31/09:32 结束的 Bar 上不得产生任何退出成交。"""
        events = [
            _bar(20240102, 9, 30, 9, 31),
            _bar(20240102, 9, 31, 9, 32),
            _bar(20240103, 9, 30, 9, 31),
            _bar(20240103, 9, 31, 9, 32),   # 末 Bar：仍早于 09:31:30 决策可用时间
        ]
        dec = [
            IntradayDecision("buy", shanghai_dt(20240102, 9, 31),
                             {"600519": 0.5}, 20240102),
            IntradayDecision("exit", shanghai_dt(20240103, 9, 31).replace(second=30),
                             {}, 20240103,
                             exit_signals={"600519": ("MANUAL", 10.0, 0.0, 0.0, "gap")}),
        ]
        result = run_timebar_backtest(
            events, dec, initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.2},
        )
        exit_fills = [f for f in result.fills if f.exit_event_id]
        assert not exit_fills, "所有 Bar 都早于决策可用时间，不得提前成交"
        assert len(result.exit_events) == 1
        assert result.exit_events[0].status == "abandoned", \
            "无合格 Bar 时 ExitEvent 必须 abandoned，不得伪造 complete"
        assert any("PENDING_EXIT_MANUAL_INCOMPLETE" == d.reason
                   for d in result.deviations)


class TestPerSymbolCausality:
    """逐证券独立判断，不用第一根 Bar 代替所有证券。"""

    def test_per_symbol_bar_start_independently_checked(self):
        """两只证券 Bar 起始时间不同：一只可退出、一只必须等待。

        600519 的 Bar start=09:32（>=决策 09:31:30）→ 可退出；
        600036 的 Bar start=09:31（<决策 09:31:30）→ 必须等待下一根。
        """
        events = [
            _bar(20240102, 9, 30, 9, 31, symbol="600519"),
            _bar(20240102, 9, 30, 9, 31, symbol="600036", o=20.0, c=20.1),
            _bar(20240102, 9, 31, 9, 32, symbol="600519"),
            _bar(20240102, 9, 31, 9, 32, symbol="600036", o=20.0, c=20.1),
            # 退出日：600036 的 09:31-09:32 Bar start=09:31（<09:31:30）
            _bar(20240103, 9, 31, 9, 32, symbol="600036", o=20.0, c=20.1),
            # 600519 的 09:32-09:33 Bar start=09:32（>=09:31:30）
            _bar(20240103, 9, 32, 9, 33, symbol="600519", o=10.0, c=10.1),
        ]
        dec = [
            IntradayDecision("buy", shanghai_dt(20240102, 9, 31),
                             {"600519": 0.4, "600036": 0.4}, 20240102),
            IntradayDecision("exit", shanghai_dt(20240103, 9, 31).replace(second=30),
                             {}, 20240103,
                             exit_signals={
                                 "600519": ("MANUAL", 10.0, 0.0, 0.0, "gap"),
                                 "600036": ("MANUAL", 20.0, 0.0, 0.0, "gap"),
                             }),
        ]
        pc = {
            (20240102, "600519"): 10.0, (20240102, "600036"): 20.0,
            (20240103, "600519"): 10.0, (20240103, "600036"): 20.0,
        }
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=pc)
        exit_fills = [f for f in result.fills if f.exit_event_id]
        # 仅 600519 退出成交；600036 因 Bar start=09:31 < 09:31:30 不得成交
        assert all(f.symbol == "600519" for f in exit_fills), (
            f"600036 不得用 09:31 开始的 Bar 退出；实际 {[(f.symbol, f.timestamp) for f in exit_fills]}"
        )
        ee_519 = [e for e in result.exit_events if e.reason == "MANUAL" and
                  any(f.symbol == "600519" and f.exit_event_id == e.exit_event_id
                      for f in exit_fills)]
        assert len(ee_519) == 1 and ee_519[0].status == "complete"


class TestExitIntentPersistence:
    """ExitIntent 在多次时间推进中不丢失、不重复创建。"""

    def test_exit_intent_survives_deferred_ticks(self):
        """迟到决策跨多根 Bar 未成交，ExitIntent 只创建一次且最终成交。"""
        events = [
            _bar(20240102, 9, 30, 9, 31),
            _bar(20240102, 9, 31, 9, 32),
        ]
        # 退出日多根 Bar 全部 start < 09:31:30，最后一根 start=09:33 可成交
        events += [_bar(20240103, 9, h, 9, h + 1) for h in (30, 31, 32, 33)]
        dec = [
            IntradayDecision("buy", shanghai_dt(20240102, 9, 31),
                             {"600519": 0.5}, 20240102),
            IntradayDecision("exit", shanghai_dt(20240103, 9, 31).replace(second=30),
                             {}, 20240103,
                             exit_signals={"600519": ("MANUAL", 10.0, 0.0, 0.0, "gap")}),
        ]
        result = run_timebar_backtest(
            events, dec, initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.2},
        )
        # ExitEvent 只能有一个（不重复创建）
        assert len(result.exit_events) == 1, "ExitIntent 不得在多次推进中重复创建"
        exit_orders = [o for o in result.orders if o.exit_event_id]
        assert len(exit_orders) == 1, "迟到的 ExitIntent 只应产生一次退出订单"
        # 决策 09:31:30 后第一个合格 Bar 是 09:32-09:33（start=09:32），
        # 成交时间戳取该 Bar 的 interval_end=09:33
        assert exit_orders[0].timestamp == shanghai_dt(20240103, 9, 33)
        assert result.exit_events[0].status == "complete"
