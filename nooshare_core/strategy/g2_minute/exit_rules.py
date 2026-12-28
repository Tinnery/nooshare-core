"""G2 Phase 6 — 分钟粒度退出规则（止盈 / 止损 / 最大持有交易日）。

裁决依据（本次实地核实，pro）：

- 内核按策略声明的单一 reason 选 trigger_price（kernel.py:121-128），无 bar 内
  路径重建、无 path_ambiguous（Phase 5 G5 实测）→ **同 Bar 双穿歧义由本模块
  显式裁决：保守选 STOP_LOSS**（TIE_BREAK）。
- execution.py:221-224 touch 型直接以 trigger_price 成交，不校验其是否落在
  执行区间 [low, high]（Phase 5 G5-3 行为锁定）→ **阈值可达性由策略侧保证**，
  镜像 units/decision.py 日线精确版的 gap/touch 二分：
    * 决策 Bar 开盘已越过阈值（open <= stop / open >= take）→ **gap**，
      冻结价无意义，交给内核用执行区间 open 成交（NEXT_OPEN 代理）；
    * 决策 Bar 盘中穿越阈值（开盘未越过）→ **touch**，声明价 = 阈值本身。
      此时 low < stop < open <= high（或 open <= high 对 take 同理），
      阈值必然落在 [low, high] 内 —— 可达性由判定式结构保证，非事后夹取。
- IntervalSlice.to_bar 不映射 is_st（intraday.py:115-128），分钟路径内核 ST
  过滤不可达（Phase 5 G3-3）→ **ST 过滤放策略层 universe**（universe.py）。
- T+1 与退出交互走内核既有路径：当日买入不可卖（rules.py:244）；退出被
  T_PLUS_1 拒 → ExitIntent 保留（kernel 仅在 SELL Fill 时扣减 remaining，
  REJECTED 不删意图；driver 合并语义同 intraday.py:395-405）→ 次交易日
  首根区间继续尝试；永不满足 → ExitEvent `abandoned` + deviation。不得绕过。
- 退出原因枚举以代码为准（models.py:285 注释：STOP_LOSS / TAKE_PROFIT /
  TARGET_WEIGHT / MANUAL）→ 到期退出用 **TARGET_WEIGHT + gap**（市价平仓
  代理），不发明新枚举值；partial/pending 重试复用同一 exit_event_id
  （_register_decision_effects：symbol in pending_exits 即跳过，不建第二个
  Trade）。

口径冻结（写入 Run Config；authority 见 experiment_config.py）：
- 触发判定与成交价基准一律 **Raw**（建仓价 = Fill.price = 含滑点 Raw 成交价，
  accounting.py first_entry_price 口径；HFQ 不参与退出判定）；
- **买入日 = 第 1 个持有交易日**；建仓当日不检查任何退出（含到期——顺延至
  次交易日日末触发时刻，对齐 units/decision.py:24 既有语义）；
- 到期触发时刻 = 该标的当日**最后一根连续竞价 Bar** 收盘（竞价桶不作到期
  判定点，driver 已排除），到期退出以次区间 open 成交（gap）；
- **停牌期间不计入持有交易日**（active_days 只含该标的有 Bar 的交易日）；
- 当日不可卖（T+1/跌停/停牌缺 Bar）→ 意图保留延后，天然由内核路径承担；
- 同一次 Run 内所有标的用同一套退出参数（MinuteExitConfig 单例注入）；
- 同 Bar 判定优先级：STOP_LOSS > MAX_HOLDING(TARGET_WEIGHT) > TAKE_PROFIT。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D

#: 与内核 ExitEvent.reason 枚举一致（models.py:285）
REASON_STOP_LOSS = "STOP_LOSS"
REASON_TAKE_PROFIT = "TAKE_PROFIT"
REASON_MAX_HOLDING = "TARGET_WEIGHT"  # 到期退出：内核既有枚举 + gap 市价代理

#: 双穿歧义的保守裁决（任务书 Phase 6 裁决 2）
TIE_BREAK = REASON_STOP_LOSS


@dataclass(frozen=True)
class MinuteExitConfig:
    """退出参数（G2 实验值；权威性查证见 experiment_config.py）。"""

    take_profit: float = 0.10
    stop_loss: float = 0.05
    max_holding_days: int = 5          # 交易日计数，买入日 = 第 1 天
    per_signal_weight: float = 0.10    # 沿用 run_backtest_v2.py:55
    authority_note: str = (
        "TP/SL 沿用 strategy 生产默认（units/decision.py:38-39）；"
        "max_holding_days 无历史批准参数，为 G2 实验冻结值"
    )

    def __post_init__(self) -> None:
        if self.take_profit <= 0 or self.stop_loss <= 0:
            raise ValueError("take_profit/stop_loss 必须为正比例")
        if self.max_holding_days < 1:
            raise ValueError("max_holding_days 至少为 1 个交易日")
        if not 0 < self.per_signal_weight <= 1:
            raise ValueError("per_signal_weight 必须在 (0,1]")


@dataclass(frozen=True)
class BarClose:
    """策略在某分钟收盘时刻可见的该标的 Bar（全部 Raw 元价）。"""

    symbol: str
    date: int
    ts: datetime            # interval_end == 本 Bar available_at == 决策时刻
    open: float
    high: float
    low: float
    close: float
    is_last_of_day: bool    # 当日最后一根连续竞价 Bar → 到期判定时刻


@dataclass(frozen=True)
class ExitDecision:
    """一条退出意图；5 元组形状与 TargetPortfolio.exit_signals 契约一致：
    (reason, reference_price, stop_price, take_price, trigger_type)。
    """

    symbol: str
    reason: str
    reference_price: Decimal
    stop_price: Decimal
    take_price: Decimal
    trigger_type: str       # touch=阈值价成交（可达性由判定式结构保证）/ gap=执行区间 open
    signal_ts: datetime
    detail: dict[str, object] = field(default_factory=dict)

    def as_exit_signal_tuple(self) -> tuple[str, float, float, float, str]:
        return (self.reason, self.reference_price, self.stop_price,
                self.take_price, self.trigger_type)


def holding_trading_days(entry_date: int, current_date: int, active_days: list[int]) -> int:
    """持有交易日计数：买入日 = 第 1 天。

    active_days 为该标的有 Bar 的交易日升序列表——停牌日不在其中，
    自然不计数（冻结口径）。
    """
    if entry_date not in active_days:
        raise ValueError(f"entry_date {entry_date} 不在活跃交易日列表")
    if current_date < entry_date:
        raise ValueError("current_date 早于 entry_date")
    return active_days.index(current_date) - active_days.index(entry_date) + 1


def evaluate_bar_close_exit(
    bar: BarClose,
    *,
    entry_date: int,
    active_days: list[int],
    ref_price: Decimal,
    cfg: MinuteExitConfig,
) -> ExitDecision | None:
    """分钟收盘时点退出判定。建仓当日返回 None（不检查任何退出）。

    判定顺序（冻结）：
    1. bar.date == entry_date → None；
    2. STOP：gap（open <= sl）或 touch（low <= sl < open）→ STOP_LOSS；
       touch 声明价 = sl，结构上 sl ∈ (low, open] ⊂ [low, high] 必可达；
    3. 到期（当日末根且 holding_trading_days >= max_holding_days）→
       TARGET_WEIGHT + gap；
    4. TAKE：gap（open >= tp）或 touch（open < tp <= high）→ TAKE_PROFIT；
    双穿（2 与 4 同时命中）→ 2 优先（STOP_LOSS，TIE_BREAK 保守裁决）。
    """
    if bar.date == entry_date:
        return None
    ref_price = D(ref_price)
    if ref_price <= 0:
        raise ValueError(f"ref_price 非法: {ref_price}")

    sl_px = ref_price * (1 - D(cfg.stop_loss))
    tp_px = ref_price * (1 + D(cfg.take_profit))

    hit_stop_gap = bar.open <= sl_px
    hit_stop_touch = (not hit_stop_gap) and (bar.low <= sl_px)
    hit_take_gap = bar.open >= tp_px
    hit_take_touch = (not hit_take_gap) and (bar.high >= tp_px)

    days = holding_trading_days(entry_date, bar.date, active_days)
    expiry_due = bar.is_last_of_day and days >= cfg.max_holding_days

    detail = {
        "stop_px": sl_px, "take_px": tp_px,
        "hit_stop": hit_stop_gap or hit_stop_touch,
        "hit_take": hit_take_gap or hit_take_touch,
        "holding_days": days, "expiry_due": expiry_due,
    }

    if hit_stop_gap or hit_stop_touch:
        ttype = "gap" if hit_stop_gap else "touch"
        return ExitDecision(
            symbol=bar.symbol, reason=REASON_STOP_LOSS,
            reference_price=ref_price, stop_price=sl_px,
            take_price=tp_px, trigger_type=ttype,
            signal_ts=bar.ts, detail=detail,
        )
    if expiry_due:
        return ExitDecision(
            symbol=bar.symbol, reason=REASON_MAX_HOLDING,
            reference_price=ref_price, stop_price=Decimal("0"), take_price=Decimal("0"),
            trigger_type="gap", signal_ts=bar.ts, detail=detail,
        )
    if hit_take_gap or hit_take_touch:
        ttype = "gap" if hit_take_gap else "touch"
        return ExitDecision(
            symbol=bar.symbol, reason=REASON_TAKE_PROFIT,
            reference_price=ref_price, stop_price=sl_px, take_price=tp_px,
            trigger_type=ttype, signal_ts=bar.ts, detail=detail,
        )
    return None
