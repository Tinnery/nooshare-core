"""绩效指标实现契约。

年化口径与 nooshare-strategy 基线一致：244 交易日/年。
每个指标的公式见 nooshare-design 的 implementation-docs/nooshare-backtest/execution-model.md。

## 采样口径（P0-5 / G2 阻塞 A）

``EquityPoint`` 同时被两种路径产出：

- **日线 Driver**：每个交易日一个点，天然是日末采样；
- **区间 Bar Driver**：每个区间一个点，一天可能有几百个点。

把分钟级权益点当作交易日参与年化会同时污染三个量：

- ``years = len(points) / 244`` —— 两天的分钟数据被算成「几百个交易日」，
  年化收益被指数级放大；
- ``stdev(returns) * sqrt(244)`` —— 收益序列是分钟频率，却按日频放大，
  波动率与夏普全错；
- ``trading_days`` 报数 —— 对外声称的交易日数变成采样点数。

因此本模块要求调用方**显式声明采样口径**，不做静默推断：

- ``PerformanceCadence.DAILY``：传入的点已经是日末采样（日线路径、或调用方
  已自行按日聚合）。原样使用。
- ``PerformanceCadence.INTRADAY``：传入的点是盘中采样。本模块先按
  ``EquityPoint.date`` 聚合为日末采样序列（同一交易日保留最后一个点，
  即当日收盘盯市结果）再计算年化量与夏普。

``EquityPoint.date`` 是 YYYYMMDD 交易日，天然带日粒度标识，无需改数据结构。

### 各指标的采样来源（明确分列，不混算）

| 指标 | 采样来源 | 理由 |
|---|---|---|
| ``annualized_return`` | 日末采样 | 年化必须按交易日复利 |
| ``annualized_volatility`` | 日末采样 | 日频波动率按 244 放大 |
| ``sharpe_ratio`` | 日末采样 | 分子分母同为日频 |
| ``annualized_turnover`` | 日末采样 | 年化换手按交易日 |
| ``trading_days`` | 日末采样 | 报数必须是交易日数 |
| ``max_drawdown`` | **完整采样路径** | 盘中回撤是真实发生的风险，只用日末会低估 |
| ``turnover`` | 日末采样均值资产 | 与年化换手同口径 |

``equity_samples`` 单独上报原始采样点数，便于审计「曲线点数 ≠ 交易日数」。
"""
from __future__ import annotations

from decimal import Decimal
from enum import Enum
from statistics import mean, stdev

from nooshare_core.backtest.domain.models import EquityPoint, Fill

TRADING_DAYS_PER_YEAR = 244


class PerformanceCadence(str, Enum):
    """绩效采样口径。调用方必须显式选择，不得依赖默认值猜测。"""

    #: 传入的 ``points`` 已经是日末采样（每交易日一个点）。
    DAILY = "daily"
    #: 传入的 ``points`` 是盘中采样，需先按交易日聚合为日末采样再年化。
    INTRADAY = "intraday"


def daily_sampled_points(points: list[EquityPoint]) -> list[EquityPoint]:
    """把任意频率的权益轨迹聚合为「每交易日最后一个点」。

    ``EquityPoint.date`` 为 YYYYMMDD，日粒度可直接从数据推导。
    同一交易日内后出现的点覆盖先出现的点，最终按日期升序返回——
    最后一个点即当日收盘盯市结果，与日线路径的单点语义一致。
    """
    by_date: dict[int, EquityPoint] = {}
    for point in points:
        by_date[point.date] = point
    return [by_date[date] for date in sorted(by_date)]


def compute_metrics(
    points: list[EquityPoint],
    fills: list[Fill],
    initial_cash: float,
    *,
    cadence: PerformanceCadence = PerformanceCadence.DAILY,
) -> dict[str, float]:
    """计算绩效指标。

    Args:
        points: 权益轨迹。``cadence`` 声明它是日末采样还是盘中采样。
        fills: 成交列表，用于换手与交易笔数。
        initial_cash: 初始现金，用于换手率分母与回本口径。
        cadence: 采样口径。盘中采样会先按交易日聚合为日末采样再年化。
            默认 ``DAILY``，与改造前的日线行为完全一致。

    Returns:
        指标字典。``trading_days`` 恒为交易日数（不是采样点数），
        ``equity_samples`` 为原始采样点数，``annualization_days`` 为 244。

    Raises:
        ValueError: ``cadence`` 不是 ``PerformanceCadence`` 成员。
    """
    if not isinstance(cadence, PerformanceCadence):
        raise ValueError(
            f"cadence 必须是 PerformanceCadence，得到 {cadence!r}；"
            "绩效采样口径必须显式声明，禁止静默混算"
        )
    if not points:
        return {}

    # 年化 / 夏普 / 换手 / 报数只用日末采样点。
    sampled = (
        daily_sampled_points(points)
        if cadence is PerformanceCadence.INTRADAY
        else list(points)
    )

    # Performance metrics remain research float values; the ledger boundary is
    # Decimal. Convert once here instead of leaking Decimal arithmetic into
    # annualization, which is a statistical estimate, not a cash balance.
    navs = [float(p.nav) for p in sampled]
    daily_assets = [float(p.total_asset) for p in sampled]
    returns = [
        navs[i] / navs[i - 1] - 1.0
        for i in range(1, len(navs))
        if navs[i - 1] > 0
    ]

    final_nav = navs[-1]
    total_return = final_nav - 1.0
    trading_days = len(sampled)
    years = trading_days / TRADING_DAYS_PER_YEAR
    annualized_return = (
        final_nav ** (1.0 / years) - 1.0 if final_nav > 0 and years > 0 else -1.0
    )

    # 最大回撤用完整采样路径：盘中回撤是真实发生的风险，只用日末会低估。
    peak = float(points[0].nav)
    max_drawdown = 0.0
    for point in points:
        nav = float(point.nav)
        peak = max(peak, nav)
        max_drawdown = min(max_drawdown, nav / peak - 1.0) if peak else max_drawdown

    volatility = (
        stdev(returns) * (TRADING_DAYS_PER_YEAR ** 0.5) if len(returns) > 1 else 0.0
    )
    sharpe = annualized_return / volatility if volatility else 0.0

    traded = float(sum((abs(f.price * f.shares) for f in fills), Decimal("0")))
    avg_asset = mean(daily_assets) if daily_assets else 0.0
    turnover = traded / avg_asset if avg_asset else 0.0
    annualized_turnover = turnover / years if years > 0 else 0.0

    return {
        "initial_cash": float(initial_cash),
        "final_nav": round(final_nav, 6),
        "total_return": round(total_return, 6),
        "annualized_return": round(annualized_return, 6),
        "max_drawdown": round(max_drawdown, 6),
        "annualized_volatility": round(volatility, 6),
        "sharpe_ratio": round(sharpe, 6),
        "turnover": round(turnover, 6),
        "annualized_turnover": round(annualized_turnover, 6),
        "trade_count": float(len(fills)),
        "trading_days": float(trading_days),
        "equity_samples": float(len(points)),
        "annualization_days": float(TRADING_DAYS_PER_YEAR),
    }


def drawdown_series(points: list[EquityPoint]) -> list[tuple[int, float]]:
    """返回 (date, drawdown) 序列，供静态报告画图。

    保留完整采样路径：盘中回撤同样要画出来，不能只画日末。
    """
    peak = 0.0
    out: list[tuple[int, float]] = []
    for p in points:
        nav = float(p.nav)
        peak = max(peak, nav)
        out.append((p.date, (nav / peak - 1.0) if peak else 0.0))
    return out


__all__ = [
    "PerformanceCadence",
    "TRADING_DAYS_PER_YEAR",
    "compute_metrics",
    "daily_sampled_points",
    "drawdown_series",
]