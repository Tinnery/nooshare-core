"""统一执行内核（Unified Execution Kernel）。

从 engine.py 和 intraday.py 抽取的共享执行逻辑。两个 Driver（Daily 和 TimeBar）
都调用 execute_step() 执行订单，保证执行语义完全一致。

职责分离：
- Driver（engine.py / intraday.py）：负责时间推进、决策收取、盯市
- Kernel（本模块）：负责订单规划、规则判定、成交执行、Trade ID 管理

验收标准：
- engine.py::run() 调用 execute_step()
- intraday.py::run_timebar_backtest() 调用 execute_step()
- 两个 Driver 最终进入同一个执行路径：execute_step() → plan_orders() + execute_orders()
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.models import (
    Bar,
    ExitEvent,
    Fill,
    Order,
    TargetDeviation,
    TargetPortfolio,
    event_id,
    exit_event_id,
)
from nooshare_core.backtest.domain.rules import RuleSet
from nooshare_core.backtest.execution.execution import ExecutionConfig, execute_orders, plan_orders


@dataclass
class ExitIntent:
    """引擎内部维护的退出意图（可变，跟踪剩余数量）。

    两个 Driver 共用同一个 ExitIntent 结构，保证退出语义一致。
    """
    exit_event_id: str
    trade_id: str
    symbol: str
    reason: str
    decision_date: int
    reference_price: Decimal
    stop_price: Decimal
    take_price: Decimal
    remaining_shares: int
    trigger_type: str = "gap"  # gap=开盘越过 touch=盘中触及
    # P1-3: 退出决策的可用时间。执行该 ExitIntent 的 Bar 必须满足
    # interval_start >= available_at，否则构成前视。Daily 为 None
    # （日线下一交易日执行，天然满足因果）。
    available_at: datetime | None = None


@dataclass
class StepResult:
    """单步执行结果。"""
    fills: list[Fill]
    orders: list[Order]
    deviations: list[TargetDeviation]
    # 更新后的状态（调用方需要回写）
    updated_pending_exits: dict[str, ExitIntent]
    updated_trade_ids: dict[str, str]
    updated_exit_events: dict[str, ExitEvent]
    updated_exit_attempt_counter: dict[str, int]
    trade_seq_delta: int  # trade_seq 增量


def execute_step(
    portfolio: Portfolio,
    bars: dict[str, Bar],
    pending_target: TargetPortfolio | None,
    pending_exits: dict[str, ExitIntent],
    trade_ids: dict[str, str],
    trade_seq: int,
    exit_events_by_id: dict[str, ExitEvent],
    *,
    run_id: str,
    cost_model: CostModel,
    rules: RuleSet,
    execution: ExecutionConfig,
    exec_date: int,
    total_asset: Decimal | float,
    timestamp: datetime | None = None,
    exit_exclude_symbols: frozenset[str] | None = None,
    exit_attempt_counter: dict[str, int] | None = None,
) -> StepResult:
    """执行一步订单：规划 → 规则判定 → 成交 → 落账。

    这是 Daily Driver 和 TimeBar Driver 共享的唯一执行路径。
    两个 Driver 各自负责时间推进和决策收取，但执行步骤都调用本函数。

    Args:
        portfolio: 账户状态（可变，会被修改）
        bars: 当前时刻的行情 {symbol: Bar}
        pending_target: 待执行目标组合（None 表示只执行退出订单）
        pending_exits: 待退出意图 {symbol: ExitIntent}
        trade_ids: Trade ID 映射 {symbol: trade_id}
        trade_seq: Trade 序列号（用于生成新 trade_id）
        exit_events_by_id: 退出事件映射 {exit_event_id: ExitEvent}
        run_id: 回测运行 ID
        cost_model: 成本模型
        rules: 交易规则
        execution: 执行配置
        exec_date: 执行日期（YYYYMMDD）
        total_asset: 当前总资产（用于目标股数换算）
        timestamp: 执行时间戳（TimeBar 需要，Daily 为 None）

    Returns:
        StepResult: 包含 fills/orders/deviations 和更新后的状态
    """
    # 1. 构造待退出意图字典供 plan_orders 使用
    if exit_attempt_counter is None:
        exit_attempt_counter = {}
    
    pending_exits_dict = {}
    for symbol, ei in pending_exits.items():
        # 为该 symbol 的本次退出尝试分配唯一序号
        attempt_seq = exit_attempt_counter.get(symbol, 0)
        exit_attempt_counter[symbol] = attempt_seq + 1
        
        pending_exits_dict[symbol] = {
            "exit_event_id": ei.exit_event_id,
            "reason": ei.reason,
            "trigger_type": ei.trigger_type,
            "trigger_price": ei.stop_price if ei.reason == "STOP_LOSS" else ei.take_price,
            "available_at": ei.available_at,
            "attempt_seq": attempt_seq,
        }

    # 2. 规划订单
    if pending_target is not None:
        planned = plan_orders(
            pending_target, portfolio, bars, total_asset,
            execution, exec_date=exec_date, run_id=run_id,
            pending_exits=pending_exits_dict,
            trade_ids=trade_ids,
            timestamp=timestamp,
            exit_exclude_symbols=exit_exclude_symbols,
        )
    else:
        # 只有退出订单，没有常规调仓
        planned = plan_orders(
            TargetPortfolio(decision_date=exec_date, weights={}),
            portfolio, bars, total_asset,
            execution, exec_date=exec_date, run_id=run_id,
            pending_exits=pending_exits_dict,
            trade_ids=trade_ids,
            timestamp=timestamp,
            exit_exclude_symbols=exit_exclude_symbols,
        )

    # 3. 执行订单
    trade_seq_mut = [trade_seq]
    fills, orders, deviations = execute_orders(
        planned, portfolio, bars, exec_date, rules, cost_model, execution,
        run_id=run_id, trade_ids=trade_ids, trade_seqs=trade_seq_mut, timestamp=timestamp,
    )

    # 4. 更新状态
    updated_pending_exits = dict(pending_exits)
    updated_trade_ids = dict(trade_ids)
    updated_exit_events = dict(exit_events_by_id)

    for fill in fills:
        # 首笔 BUY Fill 时建立 Trade ID
        if fill.side == "BUY" and fill.symbol not in updated_trade_ids:
            tid = event_id(run_id, "trade", fill.symbol, trade_seq_mut[0])
            trade_seq_mut[0] += 1
            updated_trade_ids[fill.symbol] = tid
        # SELL 时更新待退出意图
        if fill.side == "SELL" and fill.symbol in updated_pending_exits:
            updated_pending_exits[fill.symbol].remaining_shares -= fill.shares
            ee_id = updated_pending_exits[fill.symbol].exit_event_id
            if ee_id in updated_exit_events:
                old_ee = updated_exit_events[ee_id]
                if updated_pending_exits[fill.symbol].remaining_shares <= 0:
                    new_status = "complete"
                else:
                    new_status = "partial"
                updated_exit_events[ee_id] = ExitEvent(
                    exit_event_id=old_ee.exit_event_id,
                    trade_id=old_ee.trade_id,
                    decision_date=old_ee.decision_date,
                    reason=old_ee.reason,
                    reference_price=old_ee.reference_price,
                    stop_price=old_ee.stop_price,
                    take_price=old_ee.take_price,
                    status=new_status,
                    trigger_type=old_ee.trigger_type,
                    timestamp=old_ee.timestamp,
                )
            if updated_pending_exits[fill.symbol].remaining_shares <= 0:
                del updated_pending_exits[fill.symbol]
        # 完全平仓时移除 trade_id
        if fill.side == "SELL" and portfolio.shares_of(fill.symbol) == 0:
            updated_trade_ids.pop(fill.symbol, None)

    return StepResult(
        fills=fills,
        orders=orders,
        deviations=deviations,
        updated_pending_exits=updated_pending_exits,
        updated_trade_ids=updated_trade_ids,
        updated_exit_events=updated_exit_events,
        updated_exit_attempt_counter=exit_attempt_counter,
        trade_seq_delta=trade_seq_mut[0] - trade_seq,
    )


def create_exit_intent(
    run_id: str,
    trade_id: str,
    symbol: str,
    reason: str,
    decision_date: int,
    reference_price: Decimal | float,
    stop_price: Decimal | float,
    take_price: Decimal | float,
    remaining_shares: int,
    trigger_type: str = "gap",
    available_at: datetime | None = None,
) -> tuple[ExitIntent, ExitEvent]:
    """创建退出意图和对应的 ExitEvent。

    available_at 为退出决策的可用时间：TimeBar 传入真实触发时刻并写入
    ExitEvent.timestamp（退出决策触发时间），Daily 传 None 保持兼容。
    返回 (ExitIntent, ExitEvent) 对，调用方需要同时维护两个映射。
    """
    from nooshare_core.backtest.accounting.money import D

    reference_price = D(reference_price)
    stop_price = D(stop_price)
    take_price = D(take_price)
    ee_id = exit_event_id(
        run_id, trade_id, decision_date,
        reason, reference_price, stop_price, take_price,
    )
    intent = ExitIntent(
        exit_event_id=ee_id,
        trade_id=trade_id,
        symbol=symbol,
        reason=reason,
        decision_date=decision_date,
        reference_price=reference_price,
        stop_price=stop_price,
        take_price=take_price,
        remaining_shares=remaining_shares,
        trigger_type=trigger_type,
        available_at=available_at,
    )
    event = ExitEvent(
        exit_event_id=ee_id,
        trade_id=trade_id,
        decision_date=decision_date,
        reason=reason,
        reference_price=reference_price,
        stop_price=stop_price,
        take_price=take_price,
        status="pending",
        trigger_type=trigger_type,
        timestamp=available_at,
    )
    return intent, event


__all__ = ["ExitIntent", "StepResult", "execute_step", "create_exit_intent"]
