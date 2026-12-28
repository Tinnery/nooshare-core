"""Event Study: Z-score 上穿后多窗口收益分布分析。

独立于组合回测，专注于信号有效性验证。

核心问题：Z-score 上穿阈值后，未来 1/2/3/5/10 个交易日的收益分布如何？
收益阶段拆解：
  - T 收盘 → T+1 开盘（隔夜，未持仓）
  - T+1 开盘 → T+1 收盘（首日日内，持仓但不能卖出）
  - T+1 收盘 → T+k 收盘（后续持有，可执行退出）

输出：
  - 按阈值分组的收益统计（均值/中位数/分位数/胜率）
  - 可选：按市场环境（大盘涨跌）分组
"""
import logging
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd
from tqdm import tqdm

from ..infrastructure import data_loader as dl
# CostModel 内联（从 backtest_simulation 提取）
BP = 1e-4

@dataclass
class CostModel:
    commission_bp: float = 2.5   # 佣金（双边各收）
    stamp_bp: float = 5.0        # 印花税（卖出）
    slippage_bp: float = 5.0     # 滑点（双边各收）

    def buy(self, px: float) -> float:
        return px * (1 + self.slippage_bp * BP) * (1 + self.commission_bp * BP)

    def sell(self, px: float) -> float:
        return px * (1 - self.slippage_bp * BP) * (1 - self.commission_bp * BP - self.stamp_bp * BP)

log = logging.getLogger(__name__)


@dataclass
class EventStudyConfig:
    """事件研究配置。"""
    indicator_name: str = "rsi_20"
    entry_z_thresholds: list[float] = None  # 默认 [1.5, 2.0, 2.5, 3.0]
    forward_windows: list[int] = None  # 默认 [1, 2, 3, 5, 10]
    start_date: int = 20190101
    cooldown_days: int = 14
    cost_model: CostModel = None

    def __post_init__(self):
        if self.entry_z_thresholds is None:
            self.entry_z_thresholds = [1.5, 2.0, 2.5, 3.0]
        if self.forward_windows is None:
            self.forward_windows = [1, 2, 3, 5, 10]
        if self.cost_model is None:
            self.cost_model = CostModel()


def detect_zscore_crossings(
    panel: pd.DataFrame,
    entry_z: float,
    cooldown_days: int,
) -> pd.DataFrame:
    """检测 Z-score 上穿事件。

    Args:
        panel: 合并后的长表，含列 code, date, zscore, volume, is_st
        entry_z: 上穿阈值
        cooldown_days: 同股冷却期

    Returns:
        DataFrame: code, signal_date, signal_zscore
    """
    # 上穿判定：zscore(T) > entry_z 且 zscore(T-1) <= entry_z
    z_ok = panel["zscore"] > entry_z
    tradable = (panel["volume"] > 0) & (~panel["is_st"].fillna(False))
    raw = (z_ok & tradable).fillna(False)

    cross = raw & ~raw.groupby(panel["code"], sort=False).shift(1, fill_value=False)

    # 冷却期过滤
    events = []
    for code, group in panel.groupby("code", sort=False):
        group_cross = cross.loc[group.index]
        last_signal_idx = -10**9
        for idx, is_cross in group_cross.items():
            if is_cross:
                if idx - last_signal_idx >= cooldown_days:
                    events.append({
                        "code": code,
                        "signal_date": group.loc[idx, "date"],
                        "signal_zscore": group.loc[idx, "zscore"],
                    })
                    last_signal_idx = idx
                else:
                    last_signal_idx = max(last_signal_idx, idx)

    return pd.DataFrame(events)


def compute_forward_returns(
    events: pd.DataFrame,
    price_panel: pd.DataFrame,
    forward_windows: list[int],
    cost: CostModel,
) -> pd.DataFrame:
    """计算事件后多窗口收益。

    Args:
        events: DataFrame(code, signal_date, signal_zscore)
        price_panel: 长表(code, date, open, high, low, close, volume, is_st, is_limit_up)
        forward_windows: 前向窗口列表
        cost: 成本模型

    Returns:
        DataFrame: 每个事件的多窗口收益
    """
    if events.empty:
        return pd.DataFrame()

    results = []

    # 构建价格查找表
    price_lookup = {}
    for code, group in price_panel.groupby("code", sort=False):
        group_sorted = group.sort_values("date")
        price_lookup[code] = {
            "date": group_sorted["date"].to_numpy(),
            "open": group_sorted["open"].to_numpy(),
            "close": group_sorted["close"].to_numpy(),
            "volume": group_sorted["volume"].to_numpy(),
            "is_st": group_sorted["is_st"].fillna(False).to_numpy(),
            "is_limit_up": group_sorted["is_limit_up"].fillna(False).to_numpy(),
        }

    for _, event in tqdm(events.iterrows(), total=len(events), desc="compute_forward_returns"):
        code = event["code"]
        signal_date = event["signal_date"]

        if code not in price_lookup:
            continue

        pl = price_lookup[code]
        dates = pl["date"]

        # 找到信号日索引
        sig_idx = np.searchsorted(dates, signal_date)
        if sig_idx >= len(dates) or dates[sig_idx] != signal_date:
            continue

        # T+1 买入日
        entry_idx = sig_idx + 1
        if entry_idx >= len(dates):
            continue

        # 可行性过滤
        if pl["volume"][entry_idx] == 0 or pl["is_st"][entry_idx] or pl["is_limit_up"][entry_idx]:
            continue

        entry_open = pl["open"][entry_idx]
        entry_cost = cost.buy(entry_open)

        # 计算各窗口收益
        row = {
            "code": code,
            "signal_date": signal_date,
            "signal_zscore": event["signal_zscore"],
            "entry_date": dates[entry_idx],
            "entry_open": entry_open,
            "entry_cost": entry_cost,
        }

        for window in forward_windows:
            exit_idx = entry_idx + window
            if exit_idx >= len(dates):
                row[f"ret_{window}d"] = np.nan
                row[f"ret_net_{window}d"] = np.nan
                continue

            exit_close = pl["close"][exit_idx]
            exit_cost = cost.sell(exit_close)
            ret_raw = exit_close / entry_open - 1
            ret_net = exit_cost / entry_cost - 1

            row[f"ret_{window}d"] = ret_raw
            row[f"ret_net_{window}d"] = ret_net

        results.append(row)

    return pd.DataFrame(results)


def compute_phase_returns(
    events: pd.DataFrame,
    price_panel: pd.DataFrame,
    cost: CostModel,
) -> pd.DataFrame:
    """计算收益阶段拆解。

    收益阶段：
      - overnight: T 收盘 → T+1 开盘（未持仓）
      - day1_intraday: T+1 开盘 → T+1 收盘（持仓首日）
      - holding_2d: T+1 收盘 → T+3 收盘（后续持有）
      - holding_5d: T+1 收盘 → T+6 收盘

    Args:
        events: DataFrame(code, signal_date, signal_zscore)
        price_panel: 长表
        cost: 成本模型

    Returns:
        DataFrame: 每个事件的阶段收益
    """
    if events.empty:
        return pd.DataFrame()

    results = []

    # 构建价格查找表
    price_lookup = {}
    for code, group in price_panel.groupby("code", sort=False):
        group_sorted = group.sort_values("date")
        price_lookup[code] = {
            "date": group_sorted["date"].to_numpy(),
            "open": group_sorted["open"].to_numpy(),
            "close": group_sorted["close"].to_numpy(),
            "volume": group_sorted["volume"].to_numpy(),
            "is_st": group_sorted["is_st"].fillna(False).to_numpy(),
            "is_limit_up": group_sorted["is_limit_up"].fillna(False).to_numpy(),
        }

    for _, event in tqdm(events.iterrows(), total=len(events), desc="compute_phase_returns"):
        code = event["code"]
        signal_date = event["signal_date"]

        if code not in price_lookup:
            continue

        pl = price_lookup[code]
        dates = pl["date"]

        sig_idx = np.searchsorted(dates, signal_date)
        if sig_idx >= len(dates) or dates[sig_idx] != signal_date:
            continue

        entry_idx = sig_idx + 1
        if entry_idx >= len(dates):
            continue

        if pl["volume"][entry_idx] == 0 or pl["is_st"][entry_idx] or pl["is_limit_up"][entry_idx]:
            continue

        # T 日收盘（信号日）
        t_close = pl["close"][sig_idx]
        # T+1 开盘
        t1_open = pl["open"][entry_idx]
        # T+1 收盘
        t1_close = pl["close"][entry_idx]

        entry_cost = cost.buy(t1_open)

        row = {
            "code": code,
            "signal_date": signal_date,
            "signal_zscore": event["signal_zscore"],
            "entry_date": dates[entry_idx],
        }

        # 隔夜收益（未持仓）
        row["ret_overnight"] = t1_open / t_close - 1 if t_close > 0 else np.nan

        # 首日日内收益（持仓）
        row["ret_day1_intraday"] = t1_close / t1_open - 1 if t1_open > 0 else np.nan

        # 首日日内净收益（含买入成本）
        row["ret_day1_intraday_net"] = t1_close / entry_cost - 1 if entry_cost > 0 else np.nan

        # 后续持有收益
        for label, offset in [("2d", 2), ("5d", 5)]:
            exit_idx = entry_idx + offset
            if exit_idx >= len(dates):
                row[f"ret_holding_{label}"] = np.nan
                row[f"ret_holding_{label}_net"] = np.nan
                continue

            exit_close = pl["close"][exit_idx]
            exit_cost = cost.sell(exit_close)

            # 从 T+1 收盘开始算
            row[f"ret_holding_{label}"] = exit_close / t1_close - 1 if t1_close > 0 else np.nan
            # 从买入成本算（含双边成本）
            row[f"ret_holding_{label}_net"] = exit_cost / entry_cost - 1 if entry_cost > 0 else np.nan

        results.append(row)

    return pd.DataFrame(results)


def summarize_event_study(df: pd.DataFrame, group_col: Optional[str] = None) -> dict:
    """汇总事件研究结果。

    Args:
        df: 事件研究结果 DataFrame
        group_col: 可选分组列（如 signal_zscore_bin）

    Returns:
        dict: 各窗口的统计汇总
    """
    if df.empty:
        return {}

    ret_cols = [c for c in df.columns if c.startswith("ret_")]
    if not ret_cols:
        return {}

    def stats(series):
        valid = series.dropna()
        if len(valid) == 0:
            return {
                "count": 0, "mean": np.nan, "median": np.nan,
                "q25": np.nan, "q75": np.nan, "win_rate": np.nan,
            }
        return {
            "count": len(valid),
            "mean": valid.mean(),
            "median": valid.median(),
            "q25": valid.quantile(0.25),
            "q75": valid.quantile(0.75),
            "win_rate": (valid > 0).mean(),
        }

    if group_col and group_col in df.columns:
        result = {}
        for group_val, group_df in df.groupby(group_col):
            result[group_val] = {col: stats(group_df[col]) for col in ret_cols}
        return result
    else:
        return {col: stats(df[col]) for col in ret_cols}


def run_event_study(
    config: EventStudyConfig = None,
    max_stocks: Optional[int] = None,
) -> dict:
    """执行完整的事件研究。

    Args:
        config: 事件研究配置
        max_stocks: 限制股票数（测试用）

    Returns:
        dict: 各阈值的统计汇总 + 原始数据
    """
    if config is None:
        config = EventStudyConfig()

    log.info("加载数据...")
    hfq = dl.load_hfq(config.start_date)
    zs = dl.load_zscore(config.indicator_name, config.start_date)
    feas = dl.load_feasibility(config.start_date)

    if max_stocks:
        keep = set(hfq["code"].unique()) & set(zs["code"].unique()) & set(feas["code"].unique())
        keep = set(sorted(keep)[:max_stocks])
        hfq = hfq[hfq["code"].isin(keep)]
        zs = zs[zs["code"].isin(keep)]
        feas = feas[feas["code"].isin(keep)]

    # 合并面板
    panel = (
        feas.merge(hfq, on=["code", "date"], how="inner")
        .merge(zs, on=["code", "date"], how="inner")
        .sort_values(["code", "date"])
        .reset_index(drop=True)
    )

    log.info("面板大小: %d 行, %d 股票", len(panel), panel["code"].nunique())

    results = {}

    for entry_z in config.entry_z_thresholds:
        log.info("检测 Z-score > %.1f 上穿事件...", entry_z)
        events = detect_zscore_crossings(panel, entry_z, config.cooldown_days)
        log.info("  发现 %d 个事件", len(events))

        if events.empty:
            results[entry_z] = {"events": 0, "forward_returns": pd.DataFrame(), "phase_returns": pd.DataFrame()}
            continue

        # 多窗口收益
        forward_df = compute_forward_returns(events, panel, config.forward_windows, config.cost_model)

        # 阶段拆解
        phase_df = compute_phase_returns(events, panel, config.cost_model)

        # 汇总统计
        forward_stats = summarize_event_study(forward_df)
        phase_stats = summarize_event_study(phase_df)

        results[entry_z] = {
            "events": len(events),
            "forward_returns": forward_df,
            "phase_returns": phase_df,
            "forward_stats": forward_stats,
            "phase_stats": phase_stats,
        }

    return results


def print_event_study_report(results: dict) -> None:
    """打印事件研究报告。"""
    print("\n" + "=" * 80)
    print("Z-SCORE EVENT STUDY REPORT")
    print("=" * 80)

    for entry_z, data in results.items():
        print(f"\n{'─' * 80}")
        print(f"Z-score 阈值: {entry_z}")
        print(f"事件数量: {data['events']}")
        print(f"{'─' * 80}")

        if data["events"] == 0:
            print("  无事件")
            continue

        # 多窗口收益
        if "forward_stats" in data:
            print("\n【多窗口净收益统计】")
            print(f"{'窗口':<10} {'样本数':>8} {'均值':>10} {'中位数':>10} {'Q25':>10} {'Q75':>10} {'胜率':>8}")
            for col, stats in data["forward_stats"].items():
                if col.startswith("ret_net_"):
                    window = col.replace("ret_net_", "")
                    print(f"{window:<10} {stats['count']:>8} {stats['mean']:>10.4f} "
                          f"{stats['median']:>10.4f} {stats['q25']:>10.4f} {stats['q75']:>10.4f} "
                          f"{stats['win_rate']:>8.2%}")

        # 阶段拆解
        if "phase_stats" in data:
            print("\n【收益阶段拆解】")
            print(f"{'阶段':<25} {'样本数':>8} {'均值':>10} {'中位数':>10} {'胜率':>8}")
            phase_labels = {
                "ret_overnight": "隔夜(T→T+1开盘)",
                "ret_day1_intraday": "首日日内(T+1开盘→收盘)",
                "ret_day1_intraday_net": "首日日内(净成本)",
                "ret_holding_2d_net": "持有2日(净成本)",
                "ret_holding_5d_net": "持有5日(净成本)",
            }
            for col, label in phase_labels.items():
                if col in data["phase_stats"]:
                    stats = data["phase_stats"][col]
                    print(f"{label:<25} {stats['count']:>8} {stats['mean']:>10.4f} "
                          f"{stats['median']:>10.4f} {stats['win_rate']:>8.2%}")

    print("\n" + "=" * 80)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    config = EventStudyConfig(
        indicator_name="rsi_20",
        entry_z_thresholds=[1.5, 2.0, 2.5, 3.0],
        forward_windows=[1, 2, 3, 5, 10],
        start_date=20190101,
        cooldown_days=14,
    )

    results = run_event_study(config, max_stocks=None)
    print_event_study_report(results)
