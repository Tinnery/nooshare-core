"""G2 Phase 4 — Universe 收敛：36 标的 → A 股 stock，剔除北交所 bj。

本次实测（pro, psql 只读 + CSV）：
- 36 标的（minute_5d.csv 去重）在 tong.symbol_meta 全部 class='stock'；
  market.listing 交叉核对 asset_class='stock' 36/36（含 sh688041
  科创板，2022-08-12 上市 > IPO 无限制窗口）。
- symbol_meta 中 bj 前缀 stock 共 602 只，但 G1 36 标的无 bj → 剔除集为空，
  规则仍显式实现（扩样必须生效：北交所无日线参照链、涨跌停规则不可核验）。
- ST 过滤（Phase 6 裁决：内核分钟路径 is_st 不可达 → 策略层 universe）：
  market.listing_risk_status 实测窗口 2024-01-02..08 内 36 标的 0 段重叠
  （12 段历史 ST 最近止于 2023-10-19 / 起于 2024-04-24），无标的被剔除；
  机制用历史段 fixture 单测覆盖（PIT-2 义务）。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field

from .params import MINUTE_CSV

#: 剔除的市场前缀（北交所：无日线参照链、涨跌停规则不可核验）
EXCLUDED_PREFIXES: tuple[str, ...] = ("bj",)


@dataclass
class UniverseReport:
    kept: list[str] = field(default_factory=list)
    dropped_bj: list[str] = field(default_factory=list)
    dropped_non_stock: list[str] = field(default_factory=list)
    dropped_st: list[str] = field(default_factory=list)
    st_overlaps: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: 窗口内 ST 段（effective_from<=win_end 且 (to is None or to>=win_start)）
    notes: list[str] = field(default_factory=list)


def symbols_from_csv(csv_path: str = MINUTE_CSV) -> list[str]:
    """从 minute_5d.csv 提取去重标的（升序）。"""
    syms: set[str] = set()
    with open(csv_path, newline="") as fh:
        for r in csv.DictReader(fh):
            syms.add(r["symbol"])
    return sorted(syms)


def is_beijing(symbol: str) -> bool:
    return symbol[:2].lower() in EXCLUDED_PREFIXES


def filter_universe(
    symbols: list[str],
    *,
    class_by_symbol: dict[str, str],
    st_segments: dict[str, list[tuple[str, str | None]]] | None = None,
    window: tuple[str, str] = ("2024-01-02", "2024-01-08"),
) -> UniverseReport:
    """A 股 stock 收敛 + bj 剔除 + （扩样用）ST 段记录。

    Args:
        class_by_symbol: symbol → tong.symbol_meta.class（调用方实测注入，
            本模块不做 IO）。
        st_segments: symbol → [(effective_from, effective_to|None), ...]，
            来自 market.listing_risk_status。窗口重叠段记录进 report.st_overlaps
            并把该标的标记为窗口内 ST（universe 剔除候选——本轮实测 0 命中，
            行为由 fixture 测试锁定）。
    """
    rep = UniverseReport()
    for s in symbols:
        if is_beijing(s):
            rep.dropped_bj.append(s)
            continue
        if class_by_symbol.get(s) != "stock":
            rep.dropped_non_stock.append(s)
            continue
        hits: list[tuple[str, str]] = []
        for eff_from, eff_to in (st_segments or {}).get(s, []):
            if eff_from <= window[1] and (eff_to is None or eff_to >= window[0]):
                hits.append((eff_from, eff_to or "open"))
        if hits:
            rep.st_overlaps[s] = hits
            rep.dropped_st.append(s)  # ST 标的在窗口内不进 universe（策略层过滤）
            continue
        rep.kept.append(s)
    return rep
