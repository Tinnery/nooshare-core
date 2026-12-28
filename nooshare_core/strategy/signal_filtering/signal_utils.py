"""Signal generation: 截面 zscore 上穿 + 冷却期 + 当日可行性过滤。

信号定义（用户拍板 2026-11-19）：
  - trigger 日 T：zscore(T) > entry_z 且 zscore(T-1) <= entry_z（上穿），
    且距同一股票上一次 trigger >= cooldown_days 个交易日；
  - T 日本身必须可交易（非 ST、非停牌）；
  - 成交发生在 T+1（零前视），由 backtest 单元负责。

多指标支持（2026-11-20 新增）：
  - 支持同时使用 close 类指标（如 rsi_20）和 volume 类指标（如 volume_zscore_20）
  - 多指标时要求所有 zscore 列同时 > entry_z，且至少有一列发生上穿
"""
import logging

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)


def generate_triggers(
    panel: pd.DataFrame,
    entry_z: float,
    cooldown_days: int,
    zscore_cols: list[str] = None,
) -> pd.DataFrame:
    """为合并后的 per-stock panel 生成 trigger 列。

    Args:
        panel: 逐股票分组迭代的长表，需含列
            code, date, zscore*, volume, is_st
            （已按 code, date 排序；groupby(sort=False) 保持组内日期序）
        entry_z: 信号阈值
        cooldown_days: 同股信号冷却期（交易日）
        zscore_cols: zscore 列名列表（默认 ["zscore"]）。
            多列时要求所有列同时 > entry_z，且至少有一列发生上穿。

    Returns:
        panel 增加列 raw_signal / trigger（bool）。
    """
    if zscore_cols is None:
        zscore_cols = ["zscore"]
    
    # 检查列是否存在
    missing = [c for c in zscore_cols if c not in panel.columns]
    if missing:
        raise ValueError(f"panel 缺少 zscore 列: {missing}")
    
    # 所有 zscore 列同时 > entry_z
    all_above = pd.Series(True, index=panel.index)
    for col in zscore_cols:
        all_above = all_above & (panel[col] > entry_z)
    
    tradable = (panel["volume"] > 0) & (~panel["is_st"].fillna(False))
    raw = (all_above & tradable).fillna(False)
    panel["raw_signal"] = raw

    # V0.5: 统一身份列——生产面板有完整 symbol，测试/legacy 可用 code。
    # 禁止用纯数字 code 跨市场分组：若面板含 symbol 则必须用 symbol。
    _identity_col = "symbol" if "symbol" in panel.columns else "code"
    if _identity_col == "code" and panel["code"].astype(str).str.match(r'^(sh|sz|bj)[0-9]{6}$').any():
        raise ValueError(
            "面板 code 含交易所前缀但无 symbol 列：请提供完整 symbol 身份列，"
            "禁止按纯数字分组跨市场合并"
        )

    # 上穿：至少有一列从 <= entry_z 变为 > entry_z
    # 即：今日所有列都 > entry_z，且昨日至少有一列 <= entry_z
    any_cross = pd.Series(False, index=panel.index)
    for col in zscore_cols:
        # 按股票分组取前一有效交易日：全表 shift(1) 会让相邻股票的首行
        # 误用上一只股票末行的指标，造成跨股票边界污染。
        # panel 已按 (code, date) 排序，groupby(sort=False) 保持组内日期序；
        # 每组首行 previous=NaN -> prev_below=False，不会误判上穿。
        previous = panel.groupby(_identity_col, sort=False)[col].shift(1)
        prev_below = (previous <= entry_z)
        curr_above = (panel[col] > entry_z)
        any_cross = any_cross | (prev_below & curr_above)
    
    cross = raw & any_cross
    panel["cross"] = cross

    # 冷却：numpy 逐股标记（1,900 日/股 的轻循环，全市场约千万次迭代）
    trig = np.zeros(len(panel), dtype=bool)
    # V0.5: cooldown 按完整身份分组，避免 sh000001/sz000001 同数字串线
    identities = panel[_identity_col].to_numpy()
    cross_arr = cross.to_numpy()
    last_idx = -10**9
    prev_identity = None
    for i in range(len(panel)):
        if identities[i] != prev_identity:
            prev_identity = identities[i]
            last_idx = -10**9
        if cross_arr[i]:
            if i - last_idx >= cooldown_days:
                trig[i] = True
                last_idx = i
            else:
                last_idx = max(last_idx, i)  # 冷却内的上穿不触发，但刷新冷却窗口
    panel["trigger"] = trig
    return panel
