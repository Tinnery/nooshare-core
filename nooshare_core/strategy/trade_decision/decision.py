"""路径依赖退出规则与信号建仓的决策回调。

本模块实现 Strategy 决策层，配合 nooshare-backtest 的决策回调模式，
把策略语义完全留在本仓库，执行语义完全留在引擎侧。

决策语义（用户拍板 2026-11-25）：
- 建仓：T 日 trigger → T 日收盘决策给出买入目标 → T+1 开盘执行。
  可行性过滤（停牌/涨停/ST/假跳空）由引擎规则判定，被拒订单诚实留痕。
- 退出：T 日收盘按当日 OLHC 判定止盈止损（同日同时触发止损优先）。
  精确版成交逻辑：
  - 开盘价越过阈值（开盘≥止盈或开盘≤止损）→ T+1 开盘价成交（trigger_type="gap"）
  - 盘中触及阈值（最高价≥止盈或最低价≤止损，但开盘未越过）→ 以阈值价成交（trigger_type="touch"）
  - 阈值基准：建仓批次实际成交价（PositionView.first_entry_price，含滑点）。
    与旧 simulate_stock 的差异：旧口径基准另含 2.5bp 佣金，此处不含
    （差距 ~2.5bp，决策 parity 以触发日对齐为准，成交价口径差异如实存在）。
  - 建仓当日不检查退出（对齐旧 simulate_stock：买入次日收盘起检查）。
  - 跳空口径变化（如实记录）：旧口径「触发日开盘越过阈值按触发日开盘成交」，
    新口径「触发日收盘判定，次日开盘成交」——卖出价从触发日 open 变为次日 open。
- 跌停无法卖出：引擎 LIMIT_DOWN 拒单留痕；次日若退出条件仍满足，
  回调基于剩余持仓再次给出卖出目标（条件式重试，不再追踪旧口径的
  「延迟退出至跌停打开」语义）。
- 未触发退出的持仓以 hold 声明保持，不产生开盘/收盘价差导致的噪声调仓。
- 持仓期间同标的重复信号不加仓（对齐旧 simulate_stock 的单仓语义）。
- 回测期末 OPEN 持仓不强制平仓，由引擎诚实保留 OPEN 生命周期。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.domain.models import TargetPortfolio
from nooshare_core.backtest.execution.engine import DecisionContext


@dataclass(frozen=True)
class ExitRules:
    """路径依赖退出规则与仓位预算参数。"""
    take_profit: float = 0.10   # 止盈比例（相对建仓价）
    stop_loss: float = 0.05     # 止损比例（正数，如 0.05 表示 -5%）
    per_signal_weight: float = 0.10   # 单信号目标权重上限（仓位预算：10% ≈ 10 个并发仓位槽位）


def make_decision_fn(
    signals_by_date: Mapping[int, list[tuple[str, str]]],
    exit_rules: ExitRules,
    exit_events: list[dict] | None = None,
    last_decision_date: int | None = None,
) -> Callable[[DecisionContext], TargetPortfolio | None]:
    """构造决策回调。

    Args:
        signals_by_date: 决策日 -> [(symbol, signal_id), ...]（T 日 trigger 信号）。
        exit_rules: 退出规则与仓位预算参数。
        exit_events: 可选事件记录列表（回测线程内追加）：触发退出时写入
            {"decision_date", "symbol", "reason"(STOP_LOSS/TAKE_PROFIT), "reference_price"}。
            Producer（RunPackage 组装）据此还原策略层退出语义——引擎的
            Order/Trade 只表达执行事实（TARGET_WEIGHT），不猜测策略原因。
        last_decision_date: 最后一个可产生决策的交易日（回测实际末交易日）。
            该日及其后决策回调直接返回 None：不建新仓、不检查止盈止损退出，
            避免产生没有 T+1 执行日的悬挂订单。已持仓仍由引擎盯市并保持 OPEN。

    Returns:
        决策回调：收盘时点由引擎调用，返回当日目标组合或 None（无决策）。
    """
    events = exit_events if exit_events is not None else []

    def decide(ctx: DecisionContext) -> TargetPortfolio | None:
        # 末交易日无 T+1 执行日：不产生新买入，也不产生新的止盈止损退出决策。
        # 引擎仍会执行上一日 pending 并完成当日盯市，持仓保持 OPEN。
        if last_decision_date is not None and ctx.date >= last_decision_date:
            return None

        keep: list[str] = []
        held_value = Decimal(0)
        exited_any = False  # 是否有持仓触发退出（必须显式给卖出目标，不能返回 None）
        exit_signals: dict[str, tuple[str, Decimal, Decimal, Decimal]] = {}

        for pos in ctx.positions:
            # 建仓当日不检查退出（对齐旧口径：买入次日收盘起检查）
            if pos.first_entry_date == ctx.date:
                keep.append(pos.symbol)
                held_value += _mark_value(pos, ctx)
                continue
            bar = ctx.bars.get(pos.symbol)
            if bar is None:
                # 当日无行情（停牌）：无法判定触发，保持持有
                keep.append(pos.symbol)
                held_value += _mark_value(pos, ctx)
                continue
            ref = pos.first_entry_price
            sl_px = ref * (1 - D(exit_rules.stop_loss))
            tp_px = ref * (1 + D(exit_rules.take_profit))
            # 精确版止盈止损：区分开盘越过和盘中触及
            # 止损优先：同日同时触发时止损优先
            hit_stop_gap = bar.open <= sl_px  # 开盘价越过止损
            hit_stop_touch = (not hit_stop_gap) and (bar.low <= sl_px)  # 盘中触及止损
            hit_take_gap = bar.open >= tp_px  # 开盘价越过止盈
            hit_take_touch = (not hit_take_gap) and (bar.high >= tp_px)  # 盘中触及止盈
            
            hit_stop = hit_stop_gap or hit_stop_touch
            hit_take = hit_take_gap or hit_take_touch
            
            if hit_stop or hit_take:
                reason = "STOP_LOSS" if hit_stop else "TAKE_PROFIT"  # 止损优先
                # 确定触发类型：gap（开盘越过）或 touch（盘中触及）
                if hit_stop:
                    trigger_type = "gap" if hit_stop_gap else "touch"
                else:
                    trigger_type = "gap" if hit_take_gap else "touch"
                events.append({
                    "decision_date": ctx.date, "symbol": pos.symbol, "reason": reason,
                    "reference_price": ref,
                    "stop_price": sl_px, "take_price": tp_px,
                    "trigger_type": trigger_type,
                })
                exit_signals[pos.symbol] = (reason, ref, sl_px, tp_px, trigger_type)
                exited_any = True
                continue
            keep.append(pos.symbol)
            held_value += _mark_value(pos, ctx)

        new_entries: list[tuple[str, str]] = []
        for symbol, signal_id in signals_by_date.get(ctx.date, []):
            if symbol in keep:
                # 持仓期间重复信号不加仓（对齐旧语义）
                continue
            new_entries.append((symbol, signal_id))
        # 同标的多信号在同一决策日只保留一个（signal_id 语义唯一）
        seen: set[str] = set()
        unique_entries: list[tuple[str, str]] = []
        for symbol, signal_id in new_entries:
            if symbol in seen:
                continue
            seen.add(symbol)
            unique_entries.append((symbol, signal_id))

        if not unique_entries:
            if keep:
                # 无新信号：未触发持仓保持，触发持仓卖出（hold 之外的持仓目标权重 0）
                return TargetPortfolio(
                    decision_date=ctx.date, weights={}, hold=frozenset(keep),
                    exit_signals=exit_signals,
                )
            if exited_any:
                # 无 keep、无新信号，但有持仓触发退出 → 空目标组合显式卖出。
                # 不能返回 None：None 表示「无决策」，引擎不会生成卖出订单。
                return TargetPortfolio(
                    decision_date=ctx.date, weights={},
                    exit_signals=exit_signals,
                )
            return None

        # 新信号按仓位预算分配：单信号不超过 per_signal_weight，同日多信号
        # 等分空闲资金（free）；现金约束不足时引擎诚实表达（整手取整/部分成交）。
        total = ctx.total_asset if ctx.total_asset > 0 else Decimal(1)
        free = max(Decimal(0), Decimal(1) - held_value / total)
        per_new = (
            min(D(exit_rules.per_signal_weight), free / Decimal(len(unique_entries)))
            if free > 0
            else Decimal(0)
        )
        weights = {symbol: per_new for symbol, _ in unique_entries}
        signal_ids = {symbol: signal_id for symbol, signal_id in unique_entries}
        return TargetPortfolio(
            decision_date=ctx.date,
            weights=weights,
            signal_ids=signal_ids,
            hold=frozenset(keep),
            exit_signals=exit_signals,
        )

    return decide


def _mark_value(pos, ctx: DecisionContext) -> Decimal:
    """持仓估值与引擎 Portfolio.mark() 保持同一口径（V0.5 Phase D）。

    V0.4 契约：mark_price(HFQ 收盘) 为研究口径盯市价，除权日连续；
    bar.close(Raw) 只用于成交/涨跌停/成本，不得用于持仓估值。
    决策层 free_weight/held_value 必须与引擎 total_asset 同口径，
    否则同一仓位分配计算中混用 Raw/HFQ 会产生虚假权重偏差。
    无行情时回退含费用均价（保守，与引擎一致）。
    """
    bar = ctx.bars.get(pos.symbol)
    px = None
    if bar is not None:
        mark = getattr(bar, "mark_price", None)
        if mark is not None and mark > 0:
            px = mark
        elif bar.close and bar.close > 0:
            px = bar.close          # legacy bar 无 mark_price 时回退
    if px is None:
        px = pos.avg_cost
    return pos.shares * px
