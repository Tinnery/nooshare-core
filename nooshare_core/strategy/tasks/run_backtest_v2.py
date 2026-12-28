"""统一交易事实源回测任务（v2）—— **已冻结的 Legacy 路径，无 CLI 调用方**。

状态（2026-12-13）：`strategy run` 命令已退役，本模块不再有任何生产入口调用。
保留原因：`tests/unit/test_valuation_conventions.py`、`test_x5b_raw_mark.py`、
`test_resumption_pre_close.py` 仍以它为被测对象（估值口径、Raw 盯市、复牌
prev_close 语义），`scripts/` 下若干手工探针也仍导入它。删除本模块属于独立决定，
需要同时处理这些测试与脚本，不在信号生产 v1.0 范围内。

新路径：信号生产 = `tasks/generate_signal_run.py`（StrategyRun + 不可变 Signal
Dataset）；组合回测与交易事实 = nooshare-backtest 的 `portfolio-run`。

架构（用户拍板 2026-11-25）：
- 决策层（本仓库）：generate_triggers 信号 + 路径依赖退出规则（units/decision.py）
- 执行层（nooshare-backtest）：engine.run 唯一内核，Signal→Order→Fill→Trade 完整事件链
- 结果：BacktestResult schema v2（稳定事件 ID、可复现、可序列化）

本任务替代 tasks/run_backtest.py 的 simulate_stock 路径（旧路径保留为 Legacy，
不再被新任务调用）。旧 strategy.* 落库（trade_log/equity_curve/perf_summary）
不属于本任务；本任务产出 BacktestResult，由 RunPackage Producer（Phase 3）
组装并经持久化适配器写入 strategy_lab。
"""
from __future__ import annotations

import json
import logging
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from nooshare_core.backtest.execution.engine import EngineConfig, run as engine_run
from nooshare_core.backtest.accounting.costs import CostModel as EngineCostModel
from nooshare_core.backtest.domain.models import Bar
from nooshare_core.backtest.domain.rules import LimitRuleResolver, RuleSet

from ..infrastructure import data_loader as dl
from nooshare_core.strategy.contract.runpackage import build_run_package
from nooshare_core.strategy.trade_decision.decision import ExitRules, make_decision_fn
from nooshare_core.strategy.signal_filtering.signal_utils import generate_triggers

log = logging.getLogger(__name__)

# 决策层成本口径（与旧 CostModel 对齐）：commission 2.5bp 双边、
# 印花税 5bp 卖出、滑点 5bp 双边；无过户费。
STRATEGY_COST_MODEL = EngineCostModel(
    commission_bp=2.5, stamp_bp=5.0, slippage_bp=5.0, transfer_bp=0.0,
)

# 引擎规则（V0.4）：T+1、ST 股票池政策过滤（enable_st_filter 为策略政策，
# 非交易所申报限制）。fake_gap_limit 假跳空阻断已移除（合法市场波动不是
# 不可成交，见 design execution-model.md V0.4）。涨跌停规则由
# LimitRuleResolver 按执行日解析（PIT 表优先 + derived 补充缺口），
# pit_rules 在 run_backtest_v2() 内从 market.listing_price_limit 加载注入。
STRATEGY_RULESET = RuleSet(enable_t_plus_1=True, enable_st_filter=True)

# 仓位预算：单信号目标权重上限（≈10 个并发仓位槽位，可配置化前先取常量）
PER_SIGNAL_WEIGHT = 0.10

# RunPackage 信号 ID 的确定性 UUID 命名空间（同 run 同输入必同 ID）
SIGNAL_NS = uuid.uuid5(uuid.NAMESPACE_URL, "nooshare-strategy/signal/v2")

# 设计契约（zscore-experiment-universe.md）：正式开始前额外读取至少 60 个交易日。
# 预热数据只参与指标/冷却状态计算，不进入引擎回测窗口与产物。
WARMUP_TRADING_DAYS = 60


def make_run_id() -> str:
    """run_id 必须是 UUID（strategy_lab.experiment_run.run_id 为 UUID 主键，
    引擎事件 ID 与信号 ID 均以其为命名空间种子）。"""
    return str(uuid.uuid4())


def compute_warmup_start(start_date: int, trading_days: int = WARMUP_TRADING_DAYS) -> int:
    """返回 start_date 之前第 trading_days 个交易日（严格早于 start_date）。

    使用 market.trading_calendar 的交易日历精确定位；日历覆盖不足时
    退化为最早可用日期，避免阻断回测。
    """
    start = pd.to_datetime(str(start_date), format="%Y%m%d")
    # 200 自然日 ≈ 140 交易日，覆盖春节长假后仍足够取满 60 个交易日
    approx = int((start - pd.Timedelta(days=200)).strftime("%Y%m%d"))
    calendar = dl.load_calendar(approx)
    earlier = sorted({int(d.strftime("%Y%m%d")) if hasattr(d, "strftime") else int(d) for d in calendar["date"] if (int(d.strftime("%Y%m%d")) if hasattr(d, "strftime") else int(d)) < start_date})
    if not earlier:
        return approx
    if len(earlier) < trading_days:
        return earlier[0]
    return earlier[-trading_days]


def build_bars_by_date(panel: pd.DataFrame) -> dict[int, dict[str, Bar]]:
    """把合并面板转成引擎输入：{交易日: {symbol: Bar}}。

    V0.7 双口径（X5-B 实验驱动修订）：
    - open/high/low/close = Raw 可交易价格（统一 Adjusted VIEW 的 Raw 列）
    - mark_price = Raw close（账户盯市用真实价格；X5-B 实证面板首日
      HFQ 归一化在买入日 F != F_panel_start 时产生虚假账面收益，
      如 50%）。HFQ 仅用于指标/信号研究，不进入账户估值。
    - pre_close = Raw 前收盘价（涨跌停基准，Backtest 侧 Resolver 计算限价）
    - list_date / trading_days_since_list = 上市日 / 上市后第几个交易日
    - volume 为原始行情语义（不调整）；ret = hfq_return（研究参考）
    缺失行（panel merge 后 NaN）的标的当日不进入 bars（视为无行情，
    引擎判定 NO_MARKET_DATA）。
    limit_up_price/limit_down_price/no_limit 由 Backtest 的
    LimitRuleResolver 按执行日计算，本函数不猜规则。
    """
    bars: dict[int, dict[str, Bar]] = {}
    # V0.7 X5-B fix: mark_price uses the RAW close (accounting mark-to-market
    # at real prices). The previous panel-first-day HFQ normalisation carried
    # the pre-entry factor gap (F_entry / F_panel_start) into every position
    # bought mid-window: X5-B measured a fabricated +50% book gain on a
    # synthetic entry after one corporate action (F 2 -> 3, Raw flat 10).
    # Raw mark is exact for CA-free holding periods; holding periods that DO
    # contain corporate actions are excluded from MVP acceptance (CA-free
    # scope) and disclosed via RunPackage corporate_action_support=BLOCKED.
    # HFQ remains research-only (indicators / signals), never account value.
    # V0.5: 只取 panel 实际存在的列（mock/legacy 可能缺 list_date 等），
    # Bar 的对应字段保持默认 None，不猜测身份或上市状态。
    cols = ["date", "symbol", "open", "high", "low", "close",
            "close_hfq", "pre_close", "volume", "hfq_return",
            "is_st", "is_limit_up", "is_limit_down",
            "code", "list_date", "trading_days_since_list"]
    cols = [c for c in cols if c in panel.columns]
    sub = panel[cols].dropna(subset=["open", "close"])
    if "symbol" not in sub.columns:
        raise ValueError("panel 缺少 symbol 列：V0.5 禁止无完整身份构建 Bar")
    for row in sub.itertuples(index=False):
        day = bars.setdefault(row.date.year * 10000 + row.date.month * 100 + row.date.day if hasattr(row.date, "year") else int(row.date), {})
        # 从 symbol 提取 exchange（前 2 字符）和 canonical_id（剩余 6 字符）
        symbol = row.symbol
        exchange = symbol[:2] if len(symbol) >= 2 else ""
        canonical_id = symbol[2:] if len(symbol) > 2 else str(row.code)
        day[symbol] = Bar(
            date=row.date.year * 10000 + row.date.month * 100 + row.date.day if hasattr(row.date, "year") else int(row.date),
            symbol=symbol,
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            volume=float(row.volume) if pd.notna(row.volume) else None,
            ret=float(row.hfq_return) if pd.notna(row.hfq_return) else None,
            mark_price=float(row.close) if pd.notna(row.close) else None,
            pre_close=float(row.pre_close) if pd.notna(row.pre_close) else None,
            list_date=(int(getattr(row, "list_date")) if getattr(row, "list_date", None) is not None and pd.notna(getattr(row, "list_date")) else None),
            trading_days_since_list=(int(getattr(row, "trading_days_since_list"))
                                     if getattr(row, "trading_days_since_list", None) is not None and pd.notna(getattr(row, "trading_days_since_list")) else None),
            is_st=bool(row.is_st) if pd.notna(row.is_st) else False,
            is_limit_up=bool(row.is_limit_up) if pd.notna(row.is_limit_up) else False,
            is_limit_down=bool(row.is_limit_down) if pd.notna(row.is_limit_down) else False,
            canonical_id=canonical_id,
            exchange=exchange,
        )
    return bars


def collect_signals(
    panel: pd.DataFrame, run_id: str, zscore_cols: list[str],
) -> tuple[dict[int, list[tuple[str, str]]], list[dict]]:
    """trigger 行 → (决策回调输入, 完整信号记录)。

    signal_id 为确定性 UUID5（run_id + date + symbol），同输入必同 ID，
    满足 RunPackage 引用完整性校验。

    Returns:
        signals_by_date: {决策日: [(symbol, signal_id), ...]}（决策回调输入）。
        full_signals: RunPackage signals 数组元素：
            {signal_id, canonical_id, exchange, symbol, signal_date,
             feature_values(触发日各 zscore 值), reason_codes}。
            不含 OHLCV（RunPackage 校验器禁止行情数据入库）。
    """
    trig = panel[panel["trigger"] == True]  # noqa: E712
    signals_by_date: dict[int, list[tuple[str, str]]] = {}
    full_signals: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for row in trig.itertuples(index=False):
        date = row.date.year * 10000 + row.date.month * 100 + row.date.day if hasattr(row.date, "year") else int(row.date)
        symbol = row.symbol
        key = (date, symbol)
        if key in seen:
            continue
        seen.add(key)
        sid = str(uuid.uuid5(SIGNAL_NS, f"{run_id}|{date}|{symbol}"))
        signals_by_date.setdefault(date, []).append((symbol, sid))
        feature_values = {
            col: round(float(getattr(row, col)), 8)
            for col in zscore_cols if pd.notna(getattr(row, col, None))
        }
        # 从 symbol 提取 exchange 和 canonical_id
        exchange = symbol[:2] if len(symbol) >= 2 else ""
        canonical_id = symbol[2:] if len(symbol) > 2 else str(row.code)
        full_signals.append({
            "signal_id": sid,
            "canonical_id": canonical_id,
            "exchange": exchange,
            "symbol": symbol,
            "signal_date": date,
            "feature_values": feature_values,
            "reason_codes": ["ZSCORE_CROSS_UP"],
        })
    return signals_by_date, full_signals


def run_backtest_v2(
    indicator_name: str,
    entry_z: float,
    cooldown_days: int,
    take_profit: float,
    stop_loss: float,
    start_date: int,
    end_date: Optional[int] = None,
    initial_cash: float = 1_000_000.0,
    max_stocks: Optional[int] = None,
    codes: Optional[list[str]] = None,
    zscore_cols: Optional[list[str]] = None,
    run_id: Optional[str] = None,
    persist: bool = False,
) -> dict:
    """端到端 v2 回测：加载 → 信号 → 决策回调 → 引擎执行 → RunPackage → 持久化。

    Args:
        indicator_name: 指标名，逗号分隔多指标（如 "volume_zscore_20,close_hfq_rolling_zscore_20"）。
        entry_z: 入场阈值（所有指标同时 > entry_z，至少一列上穿）。
        cooldown_days: 同股触发冷却期（交易日）。
        take_profit / stop_loss: 路径依赖退出规则。
        start_date / end_date: 回测窗口（int YYYYMMDD）。
        initial_cash: 初始资金。
        max_stocks: 调试用股票数上限。
        codes: 指定股票 symbol 清单（如 ["sh600000", "sz000001"]），小样本试验用；
            None 表示全市场。指定后 hfq/feasibility/zscore 均按此清单过滤。
        zscore_cols: zscore 列名（默认按 indicator_name 推断）。
        run_id: 指定 run_id（默认自动生成 UUID；experiment_run.run_id 为 UUID 主键）。
        persist: 是否把 RunPackage 持久化到 strategy_lab（Phase 3 适配器）。

    Returns:
        {"run_id", "result", "package", "n_signals", "signals", "exit_events",
         "params", "strategy_commit", "persisted"(dict|None)}
    """
    t0 = datetime.now()
    if run_id is None:
        run_id = make_run_id()
    warmup_start = compute_warmup_start(start_date)

    # ── 1. 数据加载（只读 market.* / indicators.*）─────────────────────
    # 统一行情接口：Raw/HFQ/Volume/Amount 来自 market.daily_bar +
    # market.daily_adjustment_factor 实时计算 HFQ。
    # - open/high/low/close：Raw 可交易价格（执行、股数、限价、费用）
    # - close_hfq：HFQ 收盘价 = raw_close * adjustment_factor（研究特征）
    # - hfq_return：由完整 HFQ 序列相邻交易日计算，首条为 NULL
    # Convert int YYYYMMDD to date for SQL parameter binding
    from datetime import date as _date
    def _int_to_date(v):
        s = str(v)
        return _date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    def _end_date_cmp_value(df_date_col):
        """根据 DataFrame date 列的实际类型返回 end_date 的比较值。
        生产环境 date 列是 datetime.date（来自 PG），测试 mock 可能是 int。"""
        if end_date is None:
            return None
        sample = df_date_col.dropna().iloc[0] if len(df_date_col.dropna()) > 0 else None
        if sample is None:
            return None
        if isinstance(sample, _date):
            return _int_to_date(end_date)
        return end_date
    def _start_date_cmp_value(df_date_col):
        """根据 DataFrame date 列的实际类型返回 start_date 的比较值。"""
        sample = df_date_col.dropna().iloc[0] if len(df_date_col.dropna()) > 0 else None
        if sample is None:
            return start_date
        if isinstance(sample, _date):
            return _int_to_date(start_date)
        return start_date
    def _date_to_int(d):
        """将 datetime.date 或 int 统一转为 int YYYYMMDD。"""
        if isinstance(d, _date):
            return d.year * 10000 + d.month * 100 + d.day
        return int(d)
    bars_df = dl.load_backtest_bars(
        warmup_start, end_date, sorted(codes) if codes else None
    )
    bars_df = bars_df.sort_values(["symbol", "date"]).reset_index(drop=True)
    bars_df["hfq_return"] = bars_df.groupby("symbol")["close_hfq"].pct_change(
        fill_method=None
    )
    bars_df["hfq_return"] = bars_df["hfq_return"].replace(
        [np.inf, -np.inf], np.nan
    )
    bars_df["code"] = bars_df["symbol"].str[2:]  # 剥离前缀用于 merge
    hfq = bars_df

    # 加载时间序列 Z-Score（ddof=1，滚动标准化）
    indicators = [ind.strip() for ind in indicator_name.split(",")]
    if zscore_cols is None:
        zscore_cols = [f"zscore_{ind}" for ind in indicators]
    zs_list = []
    for ind in indicators:
        zs = dl.load_ts_zscore(ind, warmup_start, codes=sorted(codes) if codes else None)
        zs = zs.rename(columns={"zscore": f"zscore_{ind}"})
        _ed = _end_date_cmp_value(zs["date"])
        if _ed is not None:
            zs = zs[zs["date"] <= _ed]
        zs_list.append(zs)
    zs_merged = zs_list[0]
    for zs in zs_list[1:]:
        zs_merged = zs_merged.merge(zs, on=["code", "date"], how="outer")

    if max_stocks:
        # V0.5: 按完整 symbol 取交集，避免同数字跨市场股票互相挤占名额
        keep = set(hfq["symbol"].unique()) & set(zs_merged["code"].unique())
        keep = set(sorted(keep)[:max_stocks])
        hfq = hfq[hfq["symbol"].isin(keep)]
        zs_merged = zs_merged[zs_merged["code"].isin(keep)]

    # V0.5: feasibility 用完整 symbol 过滤（内部会剥离前缀查 DB）
    feas = dl.load_feasibility(
        warmup_start,
        codes=codes if codes
        else (sorted(hfq["code"].unique()) if max_stocks else None),
    )
    _ed = _end_date_cmp_value(feas["date"])
    if _ed is not None:
        feas = feas[feas["date"] <= _ed]

    # V0.7 身份修复：exchange 来自 canonical_symbol 权威 JOIN
    # （load_feasibility），不再用纯数字 code 反推交易所。
    feas = feas.copy()
    if "exchange" in feas.columns:
        # 权威 exchange 存在：构造完整 symbol；缺失身份的行显式
        # 计数并排除（指数/非 stock 行情），不猜测、不静默丢弃。
        n_unresolved = int(feas["exchange"].isna().sum())
        if n_unresolved:
            unresolved_codes = feas.loc[feas["exchange"].isna(), "code"].unique()
            log.warning(
                "run %s: feasibility 中 %d 行 (%d code) 无 canonical stock 身份，"
                "排除出面板（指数/非 stock）：%s",
                run_id, n_unresolved, len(unresolved_codes),
                sorted(str(c) for c in unresolved_codes)[:10],
            )
        feas = feas.dropna(subset=["exchange"])
        feas["symbol"] = feas["exchange"].str.lower() + feas["code"]
    else:
        # mock/legacy 数据源无 exchange 列：以 hfq (code, symbol) 映射补全。
        # 同一 code 对应多个 symbol（跨市场同数字代码）时显式报错，
        # 禁止 drop_duplicates 静默保留其一（Phase 2 P0-2）。
        sym_map_df = hfq[["code", "symbol"]].drop_duplicates()
        dup = sym_map_df[sym_map_df.duplicated("code", keep=False)]
        if not dup.empty:
            raise ValueError(
                "全市场身份歧义：以下纯数字 code 对应多个 symbol，"
                f"无法安全恢复身份: {sorted(dup['code'].unique())[:10]}"
            )
        sym_map = sym_map_df.set_index("code")["symbol"].to_dict()
        feas["symbol"] = feas["code"].map(sym_map)
    feas = feas.dropna(subset=["symbol"])

    zs_merged = zs_merged.rename(columns={"code": "symbol"})

    panel = (
        feas.merge(hfq[["symbol", "code", "date", "open", "high", "low", "close",
                        "close_hfq", "hfq_return"]],
                   on=["symbol", "date"], how="left")
        .merge(zs_merged, on=["symbol", "date"], how="left")
        .sort_values(["symbol", "date"])
        .reset_index(drop=True)
    )

    # V0.5: pre_close 按完整 symbol 计算，禁止跨市场串线
    panel["pre_close"] = panel.groupby("symbol")["close"].shift(1)

    # V0.5 X5-E fix: 除权除息日的涨跌停基准必须是除权参考价，而不是未调整的
    # 前收盘价。10 送 10 会让 Raw 价格隔夜腰斩，用未调整 pre_close 算出跌停
    # 9.00 而实际开盘 5.00 → 合法卖单被误判 OPEN_LIMIT_DOWN（实验 X5-E 实证）。
    # 复权因子 F = close_hfq / close，其比值 F_{t-1}/F_t 正是除权比例：
    #   送转：F_t = 2*F_{t-1} → ratio = 0.5 → pre_close 10 → 5（除权参考价）
    #   分红：F_t 略大于 F_{t-1} → ratio 略小于 1 → pre_close 略下调（正确）
    if {"close_hfq", "close"}.issubset(panel.columns):
        panel["_f_now"] = panel["close_hfq"] / panel["close"].replace(0, np.nan)
        panel["_f_prev"] = panel.groupby("symbol")["_f_now"].shift(1)
        ratio = (panel["_f_prev"] / panel["_f_now"]).replace(
            [np.inf, -np.inf], np.nan
        )
        # P6b (OHLCV): 不再 fillna(1.0)。因子不可得时保留 NaN，使 pre_close
        # 变为 NaN，由 Backtest RuleSet 的 LIMIT_REFERENCE_UNKNOWN 保守拒绝
        # 开盘订单——不能因为算不出除权比例就假定当日无除权。
        # 正常情形 F_t 恒定 → ratio=1，不受影响；首行 pre_close 本就为 NaN。
        panel["pre_close"] = panel["pre_close"] * ratio
        panel = panel.drop(columns=["_f_now", "_f_prev"])

    canon = dl.load_canonical_list_dates()
    # canon 的 code 是纯数字，转为带前缀 symbol 后合并。
    # mock/legacy 数据源可能没有 exchange 列，此时用 panel 已建立的
    # code -> symbol 映射补全（同一 code 多市场时会明确报错）。
    canon = canon.copy()
    if "exchange" in canon.columns:
        canon["symbol"] = canon["exchange"].str.lower() + canon["code"]
        panel = panel.merge(canon[["symbol", "list_date"]], on="symbol", how="left")
    # mock/legacy canon 无 exchange 时不做身份猜测：list_date 保持 None，
    # 由调用方（真实 DB 源）提供完整身份，禁止推断交易所。
    if "list_date" in panel.columns:
        panel["list_date"] = panel["list_date"].map(
            lambda d: int(pd.Timestamp(d).strftime("%Y%m%d")) if pd.notna(d) else None
        )

    cal = dl.load_trading_calendar()
    seq_map = {
        int(pd.Timestamp(d).strftime("%Y%m%d")): i + 1
        for i, d in enumerate(cal["cal_date"])
    }
    panel["day_seq"] = panel["date"].map(seq_map)
    if "list_date" in panel.columns:
        panel["list_seq"] = panel["list_date"].map(seq_map)
        panel["trading_days_since_list"] = (
            panel["day_seq"] - panel["list_seq"] + 1
        ).where(panel["list_seq"].notna() & panel["day_seq"].notna())
    # 无 list_date（mock/legacy）时不推断 IPO 状态，字段保持缺失。

    # ── 2. 决策层信号（T 日 trigger）───────────────────────────────────
    # 预热数据参与上穿/冷却状态计算，但不属于回测窗口与产物。
    panel = generate_triggers(
        panel, entry_z=entry_z, cooldown_days=cooldown_days,
        zscore_cols=zscore_cols,
    )
    in_window = panel["date"] >= _start_date_cmp_value(panel["date"])
    _ed = _end_date_cmp_value(panel["date"])
    if _ed is not None:
        in_window &= panel["date"] <= _ed
    eval_panel = panel.loc[in_window].copy()

    # 最后交易日没有 T+1 执行日：不产生新买入决策（引擎会把这类目标记为
    # NO_NEXT_SESSION 差异）。从信号源剔除该日，退出规则不受影响。
    if eval_panel.empty:
        last_date = None
        signal_panel = eval_panel
        n_signals_last_day = 0
    else:
        last_date = eval_panel["date"].max()  # keep original type (datetime.date or int) for comparison
        signal_panel = eval_panel.loc[eval_panel["date"] < last_date].copy()
        n_signals_last_day = int(
            eval_panel.loc[eval_panel["date"] == last_date, "trigger"].sum()
        )

    signals_by_date, full_signals = collect_signals(signal_panel, run_id, zscore_cols)
    n_signals = int(signal_panel["trigger"].sum()) if not signal_panel.empty else 0
    log.info("run %s: trigger 信号 %d 条（末日抑制 %d 条）",
             run_id, n_signals, n_signals_last_day)

    # ── 3. 引擎输入构建 ────────────────────────────────────────────────
    bars_by_date = build_bars_by_date(eval_panel)
    log.info("run %s: %d 交易日 / %d 标的有行情", run_id,
             len(bars_by_date), eval_panel["symbol"].nunique())

    # ── 4. 引擎执行（唯一内核，决策回调模式）───────────────────────────
    decision_fn = make_decision_fn(
        signals_by_date,
        ExitRules(take_profit=take_profit, stop_loss=stop_loss,
                  per_signal_weight=PER_SIGNAL_WEIGHT),
        # 屏蔽点必须是引擎实际末交易日 max(bars_by_date)，
        # 不能用 max(signals_by_date)（末段无信号时会早于真实末日）。
        last_decision_date=max(bars_by_date) if bars_by_date else None,
    )
    # 涨跌停规则：从 market.listing_price_limit 加载 PIT 规则注入 Resolver；
    # PIT 缺口（ST/BSE/IPO）由 Resolver derived 层按官方规则补充（rule_source 披露）。
    pit_rules = dl.load_limit_rule_pit()
    ruleset = RuleSet(
        enable_t_plus_1=STRATEGY_RULESET.enable_t_plus_1,
        enable_st_filter=STRATEGY_RULESET.enable_st_filter,
        limit_resolver=LimitRuleResolver(pit_rules=pit_rules),
    )
    cfg = EngineConfig(
        initial_cash=initial_cash,
        run_id=run_id,
        strategy_version=f"nooshare-strategy@{_git_commit() or 'unknown'}",
        data_version=(
            f"market.daily_bar@{start_date}-{end_date or 'latest'}"
        ),
        cost_model=STRATEGY_COST_MODEL,
        rules=ruleset,
    )
    result = engine_run(bars_by_date, decision_fn, cfg)

    log.info(
        "run %s 完成: orders=%d fills=%d trades=%d equity_points=%d",
        run_id, len(result.orders), len(result.fills),
        len(result.trades), len(result.equity_curve),
    )
    log.info("run %s 指标: %s", run_id, json.dumps(result.metrics, ensure_ascii=False))

    params = {
        "indicator_name": indicator_name, "entry_z": entry_z,
        "cooldown_days": cooldown_days, "take_profit": take_profit,
        "stop_loss": stop_loss, "start_date": start_date,
        "end_date": end_date, "initial_cash": initial_cash,
        "max_stocks": max_stocks,
        "codes": sorted(codes) if codes else None,
        "per_signal_weight": PER_SIGNAL_WEIGHT,
    }
    strategy_commit = _git_commit()

    # ── 4.1 从引擎结果中提取退出事件（引擎已维护完整身份链）────────────
    # Wave 1 后引擎直接输出 result.exit_events（ExitEvent dataclass 列表）
    # 转换为 dict 列表供 RunPackage 使用
    exit_events = [
        {
            "exit_event_id": e.exit_event_id,
            "trade_id": e.trade_id,
            "decision_date": e.decision_date,
            "reason": e.reason,
            "reference_price": e.reference_price,
            "stop_price": e.stop_price,
            "take_price": e.take_price,
            "status": e.status,
        }
        for e in result.exit_events
    ] if hasattr(result, 'exit_events') else []

    # ── 5. RunPackage 组装（Producer）──────────────────────────────────
    package = build_run_package(
        run_id=run_id,
        result=result,
        signals=full_signals,
        strategy_commit=strategy_commit,
        data_version=(
            f"market.daily_bar@{start_date}-{end_date or 'latest'}"
        ),
        exit_events=exit_events,
    )

    # ── 6. 持久化（单事务写入 strategy_lab 产物表）─────────────────────
    persisted = None
    if persist:
        from ..infrastructure.lab_persistence import persist_run_package
        universe_members = sorted({
            (s["exchange"], s["canonical_id"]) for s in full_signals
        } | {(b.exchange, b.canonical_id)
             for day in bars_by_date.values() for b in day.values()})
        persisted = persist_run_package(
            package,
            params=params,
            input_manifest={
                "tables": sorted({"indicators.listing_zscore",
                                  "market.daily_bar",
                                  "market.daily_adjustment_factor",
                                  "market.trading_calendar"}),
                "market_source_id": (
                    str(bars_df["market_source_id"].iloc[0])
                    if not bars_df.empty else "unknown"
                ),
                "input_rows": int(len(bars_df)),
                "hfq_return_definition": (
                    "adjacent close_hfq pct_change within loaded series; "
                    "first row NULL"
                ),
                "start_date": start_date,
                "end_date": end_date,
                "warmup_start_date": warmup_start,
                "warmup_trading_days": WARMUP_TRADING_DAYS,
                "n_bars": int(sum(len(d) for d in bars_by_date.values())),
            },
            universe_members=universe_members,
            universe_rule={
                "indicator_name": indicator_name, "entry_z": entry_z,
                "max_stocks": max_stocks,
            },
            start_date=start_date,
            end_date=end_date or max(bars_by_date),
            warmup_start_date=warmup_start,
            strategy_commit=strategy_commit,
            backtest_commit=_backtest_git_commit(),
        )


    return {
        "run_id": run_id,
        "result": result,
        "package": package,
        "n_signals": n_signals,
        "signals": full_signals,
        "exit_events": exit_events,
        "params": params,
        "warmup_start_date": warmup_start,
        "n_signals_last_day_suppressed": n_signals_last_day,
        "strategy_commit": strategy_commit,
        "persisted": persisted,
        "elapsed_s": (datetime.now() - t0).total_seconds(),
    }


def _git_commit() -> Optional[str]:
    """获取 nooshare-strategy 仓库的 Git 提交哈希。"""
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, timeout=5
        ).strip()
    except Exception:
        return None


def _backtest_git_commit() -> Optional[str]:
    """获取 nooshare-backtest 仓库的 Git 提交哈希。"""
    try:
        import nooshare_core.backtest
        backtest_path = Path(nooshare_core.backtest.__file__).parent
        result = subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'],
            capture_output=True, text=True, timeout=5,
            cwd=str(backtest_path)
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except Exception:
        return None
