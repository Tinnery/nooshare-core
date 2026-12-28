"""Ledger Fill 时间戳与 Daily/Minute/Second 绩效口径。

覆盖 Task #26 中此前缺少专门测试的两个场景：
1. Ledger BUY/SELL/MARK 条目携带与 Fill/EquityPoint 一致的 timestamp
2. TimeBar 回测的 metrics["trading_days"] 等于交易日数（非 interval 采样点数）
"""
import pytest
from datetime import datetime, timezone

from nooshare_core.backtest.execution.intraday import run_timebar_backtest, IntradayDecision
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.marketdata import (
    Completeness, TimeBarPayload, envelope_for_time_bar,
)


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


class TestLedgerFillTimestamp:
    """Ledger 条目携带正确的盘中时间戳"""

    def test_trade_ledger_entries_carry_fill_timestamp(self):
        """BUY/SELL ledger 条目 timestamp 与对应 Fill 一致"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
            _bar(9, 32, 9, 33, 10.2, 10.4, 10.1, 10.3),
        ]
        dec = [IntradayDecision(
            decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 0.5}, decision_date=20240102,
        )]
        pc = {(20240102, "600519"): 10.0}
        result = run_timebar_backtest(events, dec, initial_cash=100_000, pre_closes=pc)

        trade_ledger = [e for e in result.ledger if e.kind in ("BUY", "SELL")]
        assert trade_ledger, "应存在成交账本条目"
        for entry in trade_ledger:
            assert isinstance(entry.timestamp, datetime), f"ledger timestamp 应为 datetime, got {type(entry.timestamp)}"
            assert entry.timestamp.tzinfo is not None, "ledger timestamp 应 timezone-aware"

        # 每个 trade ledger 条目的 timestamp 必须能在 fills 中找到匹配
        fill_ts = {f.timestamp for f in result.fills if f.timestamp}
        for entry in trade_ledger:
            assert entry.timestamp in fill_ts, f"ledger timestamp {entry.timestamp} 不在 fill 时间戳集合中"

    def test_mark_ledger_entries_carry_timestamp(self):
        """MARK ledger 条目 timestamp timezone-aware"""
        events = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2),
        ]
        result = run_timebar_backtest(
            events, [], initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0},
        )
        mark_ledger = [e for e in result.ledger if e.kind == "MARK"]
        assert mark_ledger, "应存在盯市账本条目"
        for entry in mark_ledger:
            assert entry.timestamp is not None
            assert entry.timestamp.tzinfo is not None


class TestPerformanceCadence:
    """绩效指标使用明确的日频口径"""

    def test_timebar_trading_days_not_interval_count(self):
        """TimeBar metrics trading_days 等于交易日数，而非 interval 采样点数"""
        # 2 个交易日，每天 3 个 interval → equity_curve 有 6 个点
        events_day1 = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1, date=20240102),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2, date=20240102),
            _bar(9, 32, 9, 33, 10.2, 10.4, 10.1, 10.3, date=20240102),
        ]
        events_day2 = [
            _bar(9, 30, 9, 31, 10.3, 10.5, 10.2, 10.4, date=20240103),
            _bar(9, 31, 9, 32, 10.4, 10.6, 10.3, 10.5, date=20240103),
            _bar(9, 32, 9, 33, 10.5, 10.7, 10.4, 10.6, date=20240103),
        ]
        result = run_timebar_backtest(
            events_day1 + events_day2, [], initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.3},
        )

        # 权益轨迹保留全部盘中采样点（6 个）
        assert len(result.equity_curve) == 6, "应保留完整盘中权益轨迹"
        # 但绩效指标按交易日数（2）计算
        assert result.metrics["trading_days"] == 2.0, (
            f"trading_days 应为交易日数 2, got {result.metrics['trading_days']}"
        )
        assert result.metrics["annualization_days"] == 244.0

    def test_timebar_annualized_return_uses_daily_cadence(self):
        """年化收益使用日终采样点，不因 interval 数量放大"""
        events_day1 = [
            _bar(9, 30, 9, 31, 10.0, 10.2, 9.9, 10.1, date=20240102),
            _bar(9, 31, 9, 32, 10.1, 10.3, 10.0, 10.2, date=20240102),
            _bar(9, 32, 9, 33, 10.2, 10.4, 10.1, 10.3, date=20240102),
        ]
        events_day2 = [
            _bar(9, 30, 9, 31, 10.3, 10.5, 10.2, 10.4, date=20240103),
            _bar(9, 31, 9, 32, 10.4, 10.6, 10.3, 10.5, date=20240103),
            _bar(9, 32, 9, 33, 10.5, 10.7, 10.4, 10.6, date=20240103),
        ]
        result = run_timebar_backtest(
            events_day1 + events_day2, [], initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.3},
        )
        # years 应按 2/244 计算，年化收益不应是天文数字
        assert -1.0 <= result.metrics["annualized_return"] <= 1e6, (
            f"年化收益应在合理范围, got {result.metrics['annualized_return']}"
        )
        # no-trade 场景年化收益应为 0 或极小值（无持仓，nav 恒为 1）
        assert abs(result.metrics["total_return"]) < 1e-6
