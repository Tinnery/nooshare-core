"""G2 Phase 4 — X5-E pre_closes 注入：{(D_int, symbol): 除权参考价}。

构造法（复用 tasks/run_backtest_v2.py:350-369 的语义，逐条对齐）：

    F(D)  = close_hfq(D) / close(D)          # 复权因子（Raw 元价 → HFQ）
    ratio = F(D-1) / F(D)
    pre_close_X5E(D) = Raw close(D-1) × ratio

- D-1 为该标的 daily 序列中 D 的前一交易日（trading_calendar 由 daily_5d.csv
  实测日期集充当：…20231227/28/29 + 20240102/03/04/05/08，本次 5 日窗口每标的
  序列连续可查）。
- 除权日（10 送 10 → F_t = 2·F_{t-1} → ratio = 0.5 → pre_close 减半）与
  分红日（ratio 略小于 1）语义与日线侧完全一致；A 股涨跌停是日级约束，
  该日所有分钟区间共用同一参考价（intraday.py:245/:321/:396 注入 Bar.pre_close）。
- **P6b NaN 保守语义**：ratio 不可得（F 缺失/为 0/inf）时保留 NaN →
  该 (D, symbol) 不注入 pre_close → 内核 rules LIMIT_REFERENCE_UNKNOWN
  保守拒绝开盘订单。不得 fillna(1.0) 假定无除权。
- factor_set 实测：11111111-1111-4111-8111-111111111111
  （market.daily_adjustment_factor.adjustment_method='HFQ'，WP-12 迁移确认），
  daily_5d.csv 即该 set 的导出。
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from typing import Iterable

from .params import DAILY_CSV


@dataclass
class PreCloseReport:
    values: dict[tuple[int, str], float] = field(default_factory=dict)
    #: (D, symbol) → 原因（factor_missing / close_missing / nan_ratio）
    nan_keys: list[tuple[int, str, str]] = field(default_factory=list)
    factor_set_id: str = ""
    notes: list[str] = field(default_factory=list)


def build_pre_closes(
    dates: Iterable[int],
    *,
    csv_path: str = DAILY_CSV,
) -> PreCloseReport:
    """为目标交易日集合生成 X5-E pre_closes。

    dates: 需要注入参考价的交易日（G2 = 5 日窗口）。每标的的 D-1 取其
    自身 daily 序列（CSV 全历史，含 20080102 起 preheat）中 D 的前一行；
    CSV 内该标的无 D-1 → NaN 语义（不注入）。
    """
    want = sorted(set(dates))
    want_set = set(want)
    # symbol → [(date, close, close_hfq, factor_status), ...] 按 date 升序
    series: dict[str, list[tuple[int, float | None, float | None, str]]] = {}
    with open(csv_path, newline="") as fh:
        for r in csv.DictReader(fh):
            sym = r["symbol"]
            d = int(r["date"])
            if d > max(want_set):
                continue

            def _num(key: str) -> float | None:
                v = r.get(key)
                if v is None or v.strip() == "":
                    return None
                x = float(v)
                return None if math.isnan(x) else x

            series.setdefault(sym, []).append(
                (d, _num("close"), _num("close_hfq"), r.get("factor_status", ""))
            )

    rep = PreCloseReport()
    for sym, rows in series.items():
        rows.sort(key=lambda t: t[0])
        for i, (d, close, close_hfq, fstatus) in enumerate(rows):
            if d not in want_set:
                continue
            if i == 0:
                rep.nan_keys.append((d, sym, "no_prev_row"))
                continue
            _prev_d, prev_close, prev_hfq, _prev_fstatus = rows[i - 1][0], rows[i - 1][1], rows[i - 1][2], rows[i - 1][3]
            if prev_close is None or prev_hfq is None or close is None or close_hfq is None \
                    or prev_close <= 0 or close <= 0 or prev_hfq <= 0:
                rep.nan_keys.append((d, sym, "factor_or_close_missing"))
                continue
            f_now = close_hfq / close
            f_prev = prev_hfq / prev_close
            if f_now <= 0 or math.isinf(f_now):
                rep.nan_keys.append((d, sym, "nan_ratio"))
                continue
            ratio = f_prev / f_now
            if math.isnan(ratio) or math.isinf(ratio):
                rep.nan_keys.append((d, sym, "nan_ratio"))
                continue
            rep.values[(d, sym)] = round(prev_close * ratio, 4)
    rep.factor_set_id = "11111111-1111-4111-8111-111111111111"
    rep.notes.append(
        "D-1 按该标的自身日线序列（CSV）取前一行；窗口首日 20240102 的 D-1 "
        "实测 = 20231229（daily_5d.csv 含该日 36/36）。"
    )
    rep.notes.append(
        "实测 5 日窗口内 36 标的 F(t-1)/F(t)≠1 行数 = 0（pricing-split §3c）："
        "全部 ratio=1，pre_close = 未调整 Raw 前收；X5-E 除权路径在本 Run 不被"
        "触发（PIT-2），由历史除权 fixture 单测覆盖机制。"
    )
    return rep
