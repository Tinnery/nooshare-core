"""LEGACY first-volume path (frozen compatibility, not the provider path).

This module computes signals with its own SQL over market.daily_bar and writes
them into a self-created strategy_lab.first_volume_signal table. It does not
participate in the StrategyRun / Signal Dataset contract and must not be
extended: the provider path is theses/first_volume/plugin.py + generate.py.

首次放量信号生成模块(旧路径)。

首次放量是比 Z-score 更早的信号：成交量首次超过 10 日均量的 N 倍。
商业航天案例显示，首次放量比 Z-score 信号早 7 天，收益提升 69%。
"""
import logging
import uuid
from datetime import date
from typing import Optional

import pandas as pd

from nooshare_core.warehouse.repositories.strategy import first_volume_legacy as legacy_queries

log = logging.getLogger(__name__)


def generate_first_volume_signals(
    run_id: str,
    volume_ratio_threshold: float = 2.0,
    baseline_days: int = 10,
    start_date: date = None,
    end_date: date = None,
    symbols: Optional[list[str]] = None,
) -> pd.DataFrame:
    """生成首次放量信号。

    信号条件：成交量首次超过 baseline_days 日均量的 volume_ratio_threshold 倍。

    Args:
        run_id: 实验运行 ID
        volume_ratio_threshold: 成交量倍数阈值（默认 2.0）
        baseline_days: 基准均量天数窗口（默认 10）
        start_date: 信号起始日期
        end_date: 信号结束日期
        symbols: 限定股票列表（None 表示全部）

    Returns:
        DataFrame with columns: signal_id, symbol, signal_date, 
        volume_ratio, baseline_volume, signal_volume
    """
    start_int_dt = start_date
    end_int_dt = end_date
    df = legacy_queries.read_first_volume_candidates(
        volume_ratio_threshold=volume_ratio_threshold,
        baseline_days=baseline_days,
        start_date=start_int_dt,
        end_date=end_int_dt,
        symbols=symbols,
    )

    if df.empty:
        log.warning("No first-volume signals found (threshold=%.2f, baseline=%d days)",
                    volume_ratio_threshold, baseline_days)
        return pd.DataFrame(columns=[
            "signal_id", "run_id", "symbol", "signal_date",
            "volume_ratio", "baseline_volume", "signal_volume",
        ])
    
    # 将整数日期转为 date 类型
    df["signal_date"] = pd.to_datetime(df["signal_date"].astype(str), format="%Y%m%d").dt.date
    
    # 生成 UUID
    df["signal_id"] = [str(uuid.uuid4()) for _ in range(len(df))]
    df["run_id"] = run_id
    
    # 重命名列
    result = df[[
        "signal_id", "run_id", "symbol", "signal_date",
        "volume_ratio", "baseline_volume", "signal_volume",
    ]]
    
    log.info("Generated %d first-volume signals (threshold=%.2f, baseline=%d days)",
             len(result), volume_ratio_threshold, baseline_days)
    return result


def save_first_volume_signals(run_id: str, signals: pd.DataFrame) -> int:
    """保存首次放量信号到 strategy_lab.first_volume_signal 表。

    Args:
        run_id: 实验运行 ID
        signals: 信号 DataFrame（由 generate_first_volume_signals 返回）

    Returns:
        保存的信号数量
    """
    if signals.empty:
        return 0
    
    rows = [
        (
            row["signal_id"],
            row["run_id"],
            row["symbol"],
            row["signal_date"],
            row["volume_ratio"],
            row["baseline_volume"],
            row["signal_volume"],
        )
        for _, row in signals.iterrows()
    ]
    legacy_queries.save_first_volume_rows(rows)

    log.info("Saved %d first-volume signals for run %s", len(rows), run_id)
    return len(rows)


def compare_with_zscore_signals(
    first_volume_run_id: str,
    zscore_run_id: str,
    lookback_days: int = 30,
) -> pd.DataFrame:
    """比较首次放量信号与 Z-score 信号的时序关系。

    分析首次放量信号比 Z-score 信号早多少天。

    Args:
        first_volume_run_id: 首次放量信号的 run_id
        zscore_run_id: Z-score 信号的 run_id
        lookback_days: 向前查找的天数

    Returns:
        DataFrame with columns: symbol, first_volume_date, zscore_date, 
        days_earlier, zscore_value
    """
    return legacy_queries.compare_first_volume_signals(
        first_volume_run_id, zscore_run_id, lookback_days
    )
