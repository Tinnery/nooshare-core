"""G2 阻塞 A：盘中绩效采样口径。

问题：``compute_metrics`` 用 ``len(points) / 244`` 作为年数、用
``stdev(returns) * sqrt(244)`` 作为年化波动。区间 Bar 路径一天产出几百个
``EquityPoint``，于是：

- 两天的分钟数据被当成「几百个交易日」，年化收益被指数级放大；
- 分钟收益序列被按日频放大，年化波动与夏普全错；
- ``trading_days`` 对外报成采样点数，混淆了「曲线点数」与「交易日数」。

本文件守护三件事：

1. 盘中采样序列按日末采样口径计算的年化量，必须与**等价的日线序列完全一致**；
2. 日线路径（``cadence=DAILY``）语义不变，244 交易日口径保持原样；
3. 调用方必须显式声明口径，非法口径直接报错，不允许静默混算。
"""
from __future__ import annotations

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    TimeBarPayload,
    envelope_for_time_bar,
)
from nooshare_core.backtest.domain.metrics import (
    TRADING_DAYS_PER_YEAR,
    PerformanceCadence,
    compute_metrics,
    daily_sampled_points,
)
from nooshare_core.backtest.domain.models import EquityPoint

DATE_1 = 20240102
DATE_2 = 20240103

#: 每个交易日的盘中采样收盘 NAV 序列。两个交易日、每天若干采样点。
DAY1_NAVS = [1.00, 1.01, 1.02, 1.03, 1.04]
DAY2_NAVS = [1.04, 1.02, 1.00, 0.98, 1.05]


def _point(date: int, nav: float) -> EquityPoint:
    """构造一个权益采样点（初始资金 1.0，故 total_asset == nav）。"""
    return EquityPoint(
        date=date,
        cash=nav,
        market_value=0.0,
        total_asset=nav,
        nav=nav,
        cumulative_return=nav - 1.0,
    )


def _intraday_curve() -> list[EquityPoint]:
    """跨 2 个交易日、每天 5 个采样点的盘中权益轨迹（共 10 个点）。"""
    return [_point(DATE_1, nav) for nav in DAY1_NAVS] + [
        _point(DATE_2, nav) for nav in DAY2_NAVS
    ]


def _equivalent_daily_curve() -> list[EquityPoint]:
    """等价日线序列：只保留每天的最后一个采样点。"""
    return [_point(DATE_1, DAY1_NAVS[-1]), _point(DATE_2, DAY2_NAVS[-1])]


ANNUALIZED_KEYS = (
    "annualized_return",
    "annualized_volatility",
    "sharpe_ratio",
    "annualized_turnover",
    "trading_days",
)


class TestDailySamplingAggregation:
    """按交易日聚合的正确性。"""

    def test_daily_sampled_points_keeps_last_point_of_each_day(self):
        """同一交易日保留最后一个点（当日收盘盯市），并按日期升序返回。"""
        sampled = daily_sampled_points(_intraday_curve())
        assert [p.date for p in sampled] == [DATE_1, DATE_2]
        assert [p.nav for p in sampled] == [DAY1_NAVS[-1], DAY2_NAVS[-1]]

    def test_daily_sampled_points_is_identity_on_daily_curve(self):
        """日线序列再聚合应当是恒等操作（幂等）。"""
        daily = _equivalent_daily_curve()
        assert daily_sampled_points(daily) == daily

    def test_daily_sampled_points_ignores_input_order(self):
        """聚合结果与输入顺序无关（按 date 排序，不依赖传入顺序）。"""
        reversed_curve = list(reversed(_intraday_curve()))
        assert [p.date for p in daily_sampled_points(reversed_curve)] == [DATE_1, DATE_2]


class TestIntradayCadenceMatchesDailySequence:
    """盘中采样按日末口径算出的年化量，必须与等价日线序列一致。"""

    def test_annualized_metrics_equal_equivalent_daily_curve(self):
        intraday = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        daily = compute_metrics(
            _equivalent_daily_curve(), [], 1.0, cadence=PerformanceCadence.DAILY
        )
        for key in ANNUALIZED_KEYS:
            assert intraday[key] == daily[key], (
                f"{key} 在日末采样口径下必须与等价日线序列一致："
                f"intraday={intraday[key]} daily={daily[key]}"
            )

    def test_trading_days_is_day_count_not_sample_count(self):
        """``trading_days`` 报交易日数；``equity_samples`` 单独报采样点数。"""
        m = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        assert m["trading_days"] == 2.0, f"应为 2 个交易日，实际 {m['trading_days']}"
        assert m["equity_samples"] == 10.0, f"应为 10 个采样点，实际 {m['equity_samples']}"
        assert m["annualization_days"] == float(TRADING_DAYS_PER_YEAR)

    def test_annualized_return_is_not_inflated_by_sample_frequency(self):
        """年化收益不得因「采样点变多」而放大。

        原实现把 10 个点当成 10/244 年，收益率是日末口径的数十倍。
        """
        intraday = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        daily = compute_metrics(
            _equivalent_daily_curve(), [], 1.0, cadence=PerformanceCadence.DAILY
        )
        # 2 个交易日、总收益 +5% → 年化约 (1.05)^(244/2) - 1，极大；
        # 关键是两种口径必须相等，而不是盘中口径更大。
        assert intraday["annualized_return"] == daily["annualized_return"]
        # 反证：若按 10 个点当年数，指数会是 244/10 而不是 244/2。
        wrong_years = len(_intraday_curve()) / TRADING_DAYS_PER_YEAR
        wrong = (1.05) ** (1.0 / wrong_years) - 1.0
        assert intraday["annualized_return"] != round(wrong, 6), (
            "年化收益不得使用采样点数作为年数（这正是被修复的缺陷）"
        )

    def test_annualized_volatility_uses_daily_returns_not_minute_returns(self):
        """年化波动必须基于日收益（2 个点 → 1 个日收益），不是 9 个盘中收益。"""
        intraday = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        # 日末 NAV 序列 1.04 -> 1.05，只有一个日收益，样本不足 2 → 波动为 0。
        assert intraday["annualized_volatility"] == 0.0, (
            "2 个交易日只有 1 个日收益，年化波动应为 0；"
            f"实际 {intraday['annualized_volatility']}（说明仍在用盘中收益）"
        )

    def test_sharpe_uses_daily_cadence(self):
        """夏普分子分母同为日频；日收益不足 2 个时波动为 0，夏普为 0。"""
        intraday = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        assert intraday["sharpe_ratio"] == 0.0

    def test_volatility_matches_daily_series_with_more_days(self):
        """3 个以上交易日时，盘中口径的波动必须等于等价日线口径。"""
        intraday_curve = [
            _point(DATE_1, 1.00), _point(DATE_1, 1.05),
            _point(DATE_2, 1.04), _point(DATE_2, 0.98),
            _point(20240104, 1.03), _point(20240104, 1.06),
            _point(20240105, 1.02), _point(20240105, 1.00),
        ]
        daily_curve = [
            _point(DATE_1, 1.05), _point(DATE_2, 0.98),
            _point(20240104, 1.06), _point(20240105, 1.00),
        ]
        intraday = compute_metrics(
            intraday_curve, [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        daily = compute_metrics(daily_curve, [], 1.0, cadence=PerformanceCadence.DAILY)
        for key in ANNUALIZED_KEYS:
            assert intraday[key] == daily[key], (
                f"{key}: intraday={intraday[key]} daily={daily[key]}"
            )
        assert intraday["annualized_volatility"] > 0.0, "4 个点应有非零日波动率"

    def test_max_drawdown_uses_full_path(self):
        """最大回撤用完整采样路径：盘中回撤是真实风险，只用日末会低估。

        日末 NAV 单调上行（1.00 -> 1.10），但盘中曾跌到 0.90。
        """
        curve = [
            _point(DATE_1, 1.00), _point(DATE_1, 0.90), _point(DATE_1, 1.04),
            _point(DATE_2, 1.10),
        ]
        m = compute_metrics(curve, [], 1.0, cadence=PerformanceCadence.INTRADAY)
        # 0.90 / 1.00 - 1 = -10%
        assert m["max_drawdown"] == pytest.approx(-0.10, abs=1e-6), (
            f"盘中回撤 -10% 必须被记录，实际 {m['max_drawdown']}"
        )

    def test_total_and_final_nav_use_last_sample(self):
        """总收益/期末 NAV 取整条路径的最后一个点。"""
        m = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.INTRADAY
        )
        assert m["final_nav"] == pytest.approx(DAY2_NAVS[-1], abs=1e-6)
        assert m["total_return"] == pytest.approx(DAY2_NAVS[-1] - 1.0, abs=1e-6)

    def test_empty_points_returns_empty_dict(self):
        assert compute_metrics([], [], 1.0, cadence=PerformanceCadence.INTRADAY) == {}


class TestDailyCadenceUnchanged:
    """日线路径语义不变（244 交易日/年）。"""

    def test_daily_cadence_is_the_default(self):
        """不传 cadence 时按 DAILY 处理，与改造前行为一致。"""
        curve = _equivalent_daily_curve()
        default = compute_metrics(curve, [], 1.0)
        explicit = compute_metrics(curve, [], 1.0, cadence=PerformanceCadence.DAILY)
        assert default == explicit
        assert default["trading_days"] == 2.0
        assert default["equity_samples"] == 2.0

    def test_daily_cadence_does_not_aggregate(self):
        """DAILY 口径原样使用传入点，不做任何聚合（即使一天有多个点）。"""
        m = compute_metrics(
            _intraday_curve(), [], 1.0, cadence=PerformanceCadence.DAILY
        )
        # 不做聚合 → 10 个点全被当交易日（这正是调用方选错口径的后果，
        # 但至少口径是显式声明的，不是静默推断）。
        assert m["trading_days"] == 10.0
        assert m["equity_samples"] == 10.0

    def test_daily_244_days_annualizes_to_total_return(self):
        """244 个日末采样点 → 恰好 1 年 → 年化收益等于总收益。"""
        curve = [_point(DATE_1, 1.0 + 0.001 * i) for i in range(244)]
        # 用不同日期，避免被当作同一天聚合
        curve = [
            EquityPoint(
                date=20240101 + i, cash=1.0 + 0.001 * i, market_value=0.0,
                total_asset=1.0 + 0.001 * i, nav=1.0 + 0.001 * i,
                cumulative_return=0.001 * i,
            )
            for i in range(244)
        ]
        m = compute_metrics(curve, [], 1.0, cadence=PerformanceCadence.DAILY)
        years = 244 / TRADING_DAYS_PER_YEAR
        assert years == 1.0
        assert m["annualized_return"] == pytest.approx(m["total_return"], abs=1e-6)


class TestCadenceMustBeExplicit:
    """口径必须显式，非法值不得静默降级。"""

    @pytest.mark.parametrize("bad", ["intraday", "DAILY", 1, None, object()])
    def test_invalid_cadence_raises(self, bad):
        with pytest.raises(ValueError, match="cadence"):
            compute_metrics(_intraday_curve(), [], 1.0, cadence=bad)

    def test_cadence_enum_values(self):
        assert PerformanceCadence.DAILY.value == "daily"
        assert PerformanceCadence.INTRADAY.value == "intraday"


# ---------------------------------------------------------------------------
# 端到端：真实区间 Bar Driver 的指标口径
# ---------------------------------------------------------------------------


def _tb(date: int, h0: int, m0: int, h1: int, m1: int, o: float, c: float):
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o, high=max(o, c) + 0.2, low=min(o, c) - 0.1, close=c,
        volume=10_000.0, completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id="600519", exchange="sh", payload=payload,
        source_id="cadence", source_version="v1",
    )


class TestEndToEndIntradayMetrics:
    """区间 Bar Driver 产出的 metrics 必须已经是日频口径。"""

    def _run(self):
        events = []
        for date, px_seq in (
            (DATE_1, [10.0, 10.1, 10.2, 10.3]),
            (DATE_2, [10.3, 10.5, 10.4, 10.6]),
        ):
            for idx in range(4):
                events.append(_tb(
                    date, 9, 30 + idx, 9, 31 + idx,
                    o=px_seq[idx], c=px_seq[idx] + 0.05,
                ))
        decisions = [
            IntradayDecision("buy", shanghai_dt(DATE_1, 9, 31),
                             {"600519": 0.5}, DATE_1),
        ]
        return run_timebar_backtest(
            events, decisions, initial_cash=100_000,
            pre_closes={(DATE_1, "600519"): 10.0, (DATE_2, "600519"): 10.3},
        )

    def test_equity_curve_keeps_every_interval_sample(self):
        """权益轨迹保留全部盘中采样点（不因绩效口径而丢点）。"""
        result = self._run()
        assert len(result.equity_curve) == 8, (
            f"应保留 8 个盘中采样点，实际 {len(result.equity_curve)}"
        )

    def test_metrics_trading_days_is_trading_day_count(self):
        """``trading_days`` 是交易日数，不是采样点数。"""
        result = self._run()
        assert result.metrics["trading_days"] == 2.0
        assert result.metrics["equity_samples"] == 8.0

    def test_disclosure_declares_the_cadence(self):
        """口径写进 disclosure，可审计 —— 不允许静默。"""
        result = self._run()
        assert result.disclosure["performance_cadence"] == "intraday"

    def test_metrics_equal_equivalent_daily_aggregation(self):
        """端到端 metrics 必须等于「同一 equity_curve 手工日末聚合」的结果。"""
        result = self._run()
        sampled = daily_sampled_points(result.equity_curve)
        expected = compute_metrics(
            sampled, result.fills, 100_000.0, cadence=PerformanceCadence.DAILY
        )
        for key in ANNUALIZED_KEYS:
            assert result.metrics[key] == expected[key], (
                f"{key}: driver={result.metrics[key]} manual={expected[key]}"
            )