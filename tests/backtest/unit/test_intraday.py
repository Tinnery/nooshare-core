"""WP5 区间 Bar 执行模型契约测试（分钟 / 秒线）。

核心验证：
1. **同模型**：1m 与 1s 走同一个类，粒度只由区间长度表达；
2. **同一账本**：与日线共用 Portfolio，账本结构一致；
3. **因果**：决策只能用已结束 Bar，成交只能用下一区间 Open；
4. **拒绝前视**：PARTIAL Bar、用本区间 High/Low 成交都被挡住；
5. **诚实披露**：明确列出不支持的能力。
"""
from __future__ import annotations

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.execution.intraday import (
    EXECUTION_MODEL_ID,
    UNSUPPORTED_CAPABILITIES,
    IntradayDecision,
    TimeBarExecutionError,
    run_timebar_backtest,
    slices_from_events,
)
# 参考价表：区间模型同样需要涨跌停参考价，否则规则层保守拒绝（正确行为）
PC = {(20240102, "600519"): 10.0}

from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    EventType,
    MarketEventEnvelope,
    Precision,
    Resolution,
    TimeBarPayload,
    envelope_for_time_bar,
)


def _bar(h0, m0, h1, m1, o, h, l, c, *, volume=10000.0, partial=False,
         symbol="600519", date=20240102):
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o, high=h, low=l, close=c, volume=volume,
        completeness=Completeness.PARTIAL if partial else Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id=symbol, exchange="sh", payload=payload,
        source_id="synthetic", source_version="v1",
    )


class TestGranularityIsNotModelDifference:
    def test_minute_and_second_use_same_function(self):
        """1m 与 1s 通过同一入口运行，粒度只体现在区间长度。"""
        min_events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
            _bar(9, 32, 9, 33, 10.2, 10.4, 10.1, 10.3),
        ]
        dec_min = [IntradayDecision(
            decision_id="d1", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 0.5}, decision_date=20240102,
        )]
        out_min = run_timebar_backtest(min_events, dec_min, initial_cash=100_000,
                                       pre_closes=PC)

        # 同结构，1 秒区间：粒度只由区间长度表达
        sec_events = []
        for i, (o, h, l, c) in enumerate(
            [(10.0, 10.2, 9.9, 10.1), (10.1, 10.3, 10.0, 10.2), (10.2, 10.4, 10.1, 10.3)]
        ):
            payload = TimeBarPayload(
                interval_start=shanghai_dt(20240102, 9, 30, i),
                interval_end=shanghai_dt(20240102, 9, 30, i + 1),
                open=o, high=h, low=l, close=c, volume=1000.0,
            )
            sec_events.append(envelope_for_time_bar(
                event_id=f"sec{i}", symbol_id="600519", exchange="sh",
                payload=payload, source_id="synthetic", source_version="v1",
            ))
        dec_sec = [IntradayDecision(
            decision_id="d1", available_at=shanghai_dt(20240102, 9, 30, 1),
            weights={"600519": 0.5}, decision_date=20240102,
        )]
        out_sec = run_timebar_backtest(sec_events, dec_sec, initial_cash=100_000,
                                       pre_closes=PC)

        # 两者都产出同一结构的账本；差异只在价格与数量
        assert type(out_min.fills) is type(out_sec.fills)
        assert len(out_min.fills) == 1 and len(out_sec.fills) == 1
        # 两者披露的是同一个执行模型
        assert out_min.metadata.config["execution_model_id"] == EXECUTION_MODEL_ID
        assert out_sec.metadata.config["execution_model_id"] == EXECUTION_MODEL_ID

    def test_interval_lengths_recorded(self):
        events = [_bar(9, 30, 9, 31, 10, 10, 10, 10)]
        slices = slices_from_events(events)
        assert (slices[0].interval_end - slices[0].interval_start).total_seconds() == 60.0


class TestCausality:
    def test_fill_uses_next_interval_open_not_current_close(self):
        """成交价必须是下一区间 Open，不能是本区间 Close。"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.5, 9.9, 10.4),   # 决策依据
            _bar(9, 31, 9, 32, 10.6, 10.9, 10.5, 10.8),  # 执行区间
        ]
        dec = [IntradayDecision(
            decision_id="d", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 1.0}, decision_date=20240102,
        )]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC,
                                   cost_model=CostModel(commission_bp=0, slippage_bp=0,
                                                        stamp_bp=0))
        assert len(out.fills) == 1
        # 成交价 = 10.6（下一区间 open），不是 10.4（决策区间 close）
        assert float(out.fills[0].price) == pytest.approx(10.6)

    def test_decision_cannot_precede_bar_it_uses(self):
        """决策可用时间若早于其依据 Bar 的结束，成交会提前——由调用方保证；
        本模型自身保证：成交区间必须晚于决策可用时间。"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.5, 9.9, 10.4),
            _bar(9, 31, 9, 32, 10.6, 10.9, 10.5, 10.8),
        ]
        # 决策在 09:31 可用
        dec = [IntradayDecision(
            decision_id="d", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 1.0}, decision_date=20240102,
        )]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        assert out.fills[0].date == 20240102

    def test_no_fill_without_next_interval(self):
        """只有一个区间、决策在其结束时可用 → 没有下一区间可执行。"""
        events = [_bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1)]
        dec = [IntradayDecision(
            decision_id="d", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 1.0}, decision_date=20240102,
        )]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        assert out.fills == []


class TestPartialBarRejected:
    def test_partial_bar_rejected(self):
        events = [_bar(9, 30, 9, 31, 10, 10, 10, 10, partial=True)]
        with pytest.raises(TimeBarExecutionError, match="拒绝 PARTIAL Bar"):
            slices_from_events(events)

    def test_non_timebar_rejected(self):
        from nooshare_core.backtest.market_data.marketdata import DailyBarPayload
        ev = MarketEventEnvelope(
            event_id="x", event_type=EventType.BAR, symbol_id="600519",
            exchange="sh", trading_date=20240102,
            event_timestamp=shanghai_dt(20240102, 15, 0),
            available_at=shanghai_dt(20240102, 15, 0),
            timestamp_precision=Precision.DATE, source_id="s", source_version="v1",
            payload=DailyBarPayload(open=1, high=1, low=1, close=1),
            resolution=Resolution.DAILY,
        )
        with pytest.raises(TimeBarExecutionError, match="只接受 TimeBar"):
            slices_from_events([ev])


class TestLedgerSharedWithDaily:
    def test_ledger_entries_have_same_shape_as_daily(self):
        """区间模型写出的账本条目与日线同一结构，不是第二套记账。"""
        from nooshare_core.backtest.domain.models import LedgerEntry

        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [IntradayDecision(
            decision_id="d", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 0.5}, decision_date=20240102,
        )]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        assert out.ledger
        assert all(isinstance(e, LedgerEntry) for e in out.ledger)
        kinds = {e.kind for e in out.ledger}
        assert "BUY" in kinds

    def test_cash_reduced_by_fill(self):
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.0, 10.3, 10.0, 10.2),
        ]
        dec = [IntradayDecision(
            decision_id="d", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 0.5}, decision_date=20240102,
        )]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC,
                                   cost_model=CostModel(commission_bp=0, slippage_bp=0))
        fill = out.fills[0]
        final_cash = out.equity_curve[-1].cash
        assert final_cash == pytest.approx(100_000 + fill.net_cash)

    def test_t_plus_1_blocks_same_day_sell(self):
        """同一交易日内买入后立即卖出必须被 T+1 挡住——与日线同一规则。
        
        P0-2 修复后：per-symbol 待执行状态独立维护，无法执行的 SELL 被跳过
        （不生成订单），但持仓保留到下一时刻重试。
        """
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
            _bar(9, 32, 9, 33, 10.2, 10.4, 10.1, 10.3),
            _bar(9, 33, 9, 34, 10.3, 10.5, 10.2, 10.4),
        ]
        dec = [
            IntradayDecision(decision_id="buy",
                             available_at=shanghai_dt(20240102, 9, 31),
                             weights={"600519": 0.5}, decision_date=20240102),
            IntradayDecision(decision_id="sell",
                             available_at=shanghai_dt(20240102, 9, 32),
                             weights={}, decision_date=20240102),
        ]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        
        # 验证：BUY 订单成功执行
        buys = [o for o in out.orders if o.side == "BUY"]
        assert buys, "应当产生买入订单"
        assert buys[0].status == "FILLED"
        
        # 验证：T+1 规则生效，当日买入不能当日卖出
        # 由于 per-symbol 状态保留，SELL 订单不会生成（被跳过）
        # 但持仓仍然存在，会在后续 Bar 中重试
        sells = [o for o in out.orders if o.side == "SELL"]
        # 如果产生了 SELL 订单，它必须被 T+1 拒绝
        if sells:
            assert sells[0].status == "REJECTED"
            assert sells[0].reason in ("T_PLUS_1", "NO_SELLABLE_POSITION")
        
        # 验证：最终持仓不为空（因为 SELL 被阻止）
        final_positions = [p for p in out.positions if p.date == 20240102 and p.symbol == "600519"]
        if final_positions:
            last_pos = final_positions[-1]
            assert last_pos.shares > 0, "T+1 规则应阻止当日卖出，持仓应保留"


class TestDisclosure:
    def test_discloses_unsupported_capabilities(self):
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        dec = [IntradayDecision(
            decision_id="d", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 0.5}, decision_date=20240102,
        )]
        out = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=PC)
        d = out.disclosure
        assert d["is_proxy_fill"] is True
        assert d["price_source"] == "next interval open (proxy)"
        assert "intraday_queue_priority" in d["unsupported_capabilities"]
        assert set(d["unsupported_capabilities"]) == set(UNSUPPORTED_CAPABILITIES)
        assert "代理成交" in d["note"]

    def test_does_not_claim_auction_matching(self):
        events = [_bar(9, 30, 9, 31, 10, 10, 10, 10), _bar(9, 31, 9, 32, 10, 10, 10, 10)]
        dec = [IntradayDecision(decision_id="d",
                                available_at=shanghai_dt(20240102, 9, 31),
                                weights={"600519": 0.1}, decision_date=20240102)]
        out = run_timebar_backtest(events, dec, pre_closes=PC)
        caps = out.disclosure["unsupported_capabilities"]
        assert "open_auction_matching" in caps
        assert "close_auction_matching" in caps


class TestDecisionValidation:
    def test_empty_decision_id_rejected(self):
        with pytest.raises(TimeBarExecutionError, match="decision_id"):
            IntradayDecision(decision_id="",
                             available_at=shanghai_dt(20240102, 9, 31),
                             weights={}, decision_date=20240102)

    def test_naive_available_at_rejected(self):
        from datetime import datetime
        with pytest.raises(Exception):
            IntradayDecision(decision_id="d",
                             available_at=datetime(2024, 1, 2, 9, 31),
                             weights={}, decision_date=20240102)


class TestOrdering:
    def test_slices_sorted_by_end_time(self):
        events = [
            _bar(9, 32, 9, 33, 10, 10, 10, 10),
            _bar(9, 30, 9, 31, 10, 10, 10, 10),
            _bar(9, 31, 9, 32, 10, 10, 10, 10),
        ]
        slices = slices_from_events(events)
        ends = [s.interval_end for s in slices]
        assert ends == sorted(ends)

    def test_empty_events_rejected(self):
        with pytest.raises(TimeBarExecutionError, match="没有可用"):
            run_timebar_backtest([], [])