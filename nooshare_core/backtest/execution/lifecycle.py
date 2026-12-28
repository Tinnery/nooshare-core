"""共享交易生命周期管理。

从 engine.py 抽取的可复用函数，供 Daily Driver 和 TimeBar Driver 共用。
统一 Order → Fill → Trade → Allocation → ExitEvent → BacktestResult 链路。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.trades import build_trades
from nooshare_core.backtest.domain.metrics import PerformanceCadence
from nooshare_core.backtest.domain.models import (
    BacktestResult,
    CostSummary,
    EquityPoint,
    ExitEvent,
    Fill,
    Order,
    PositionSnapshot,
    RunMetadata,
    TargetDeviation,
    event_id,
    exit_event_id,
)


def create_order(
    run_id: str,
    date: int,
    symbol: str,
    side: str,
    requested_shares: int,
    target_weight: float,
    decision_date: int,
    *,
    order_seq: int,
    timestamp: datetime | None = None,
    exit_event_id: str = "",
    trade_id: str = "",
    decision_reason: str = "",
    trigger_type: str = "",
    trigger_price: Decimal | float = Decimal("0"),
    canonical_id: str = "",
    exchange: str = "",
) -> Order:
    """创建订单，生成确定性 order_id。"""
    oid = event_id(run_id, "order", date, order_seq)
    return Order(
        date=date,
        symbol=symbol,
        side=side,
        requested_shares=requested_shares,
        target_weight=target_weight,
        order_id=oid,
        decision_date=decision_date,
        exit_event_id=exit_event_id,
        trade_id=trade_id,
        decision_reason=decision_reason,
        trigger_type=trigger_type,
        trigger_price=trigger_price,
        canonical_id=canonical_id,
        exchange=exchange,
        timestamp=timestamp,
    )


def create_fill(
    run_id: str,
    order: Order,
    shares: int,
    price: Decimal | float,
    costs: CostModel,
    *,
    fill_seq: int,
    trade_id: str = "",
    timestamp: datetime | None = None,
) -> Fill:
    """创建成交，计算费用并生成确定性 fill_id。"""
    bd = costs.breakdown(price, shares, order.side)
    fid = event_id(order.order_id, "fill", order.date, fill_seq)
    return Fill(
        date=order.date,
        symbol=order.symbol,
        side=order.side,
        shares=shares,
        price=bd["price"],
        commission=bd["commission"],
        stamp_duty=bd["stamp_duty"],
        transfer_fee=bd["transfer_fee"],
        slippage=bd["slippage"],
        fill_id=fid,
        order_id=order.order_id,
        trade_id=trade_id,
        exit_event_id=order.exit_event_id,
        canonical_id=order.canonical_id,
        exchange=order.exchange,
        timestamp=timestamp,
    )


def update_order_status(
    order: Order,
    status: str,
    filled_shares: int,
    reason: str = "",
) -> Order:
    """更新订单状态。"""
    return Order(
        date=order.date,
        symbol=order.symbol,
        side=order.side,
        requested_shares=order.requested_shares,
        target_weight=order.target_weight,
        status=status,
        reason=reason,
        order_id=order.order_id,
        signal_id=order.signal_id,
        decision_date=order.decision_date,
        canonical_id=order.canonical_id,
        exchange=order.exchange,
        filled_shares=filled_shares,
        exit_event_id=order.exit_event_id,
        trade_id=order.trade_id,
        decision_reason=order.decision_reason,
        trigger_type=order.trigger_type,
        trigger_price=order.trigger_price,
        timestamp=order.timestamp,
    )


def create_exit_event(
    run_id: str,
    trade_id: str,
    decision_date: int,
    reason: str,
    reference_price: Decimal | float,
    stop_price: Decimal | float,
    take_price: Decimal | float,
    trigger_type: str,
    *,
    timestamp: datetime | None = None,
) -> ExitEvent:
    """创建退出事件，生成确定性 exit_event_id。"""
    from nooshare_core.backtest.accounting.money import D

    reference_price = D(reference_price)
    stop_price = D(stop_price)
    take_price = D(take_price)
    ee_id = exit_event_id(
        run_id, trade_id, decision_date,
        reason, reference_price, stop_price, take_price,
    )
    return ExitEvent(
        exit_event_id=ee_id,
        trade_id=trade_id,
        decision_date=decision_date,
        reason=reason,
        reference_price=reference_price,
        stop_price=stop_price,
        take_price=take_price,
        status="pending",
        trigger_type=trigger_type,
        timestamp=timestamp,
    )


def update_exit_event_status(
    exit_event: ExitEvent,
    status: str,
) -> ExitEvent:
    """更新退出事件状态。"""
    return ExitEvent(
        exit_event_id=exit_event.exit_event_id,
        trade_id=exit_event.trade_id,
        decision_date=exit_event.decision_date,
        reason=exit_event.reason,
        reference_price=exit_event.reference_price,
        stop_price=exit_event.stop_price,
        take_price=exit_event.take_price,
        status=status,
        trigger_type=exit_event.trigger_type,
        timestamp=exit_event.timestamp,
    )


def _cadence_of(metadata: RunMetadata) -> PerformanceCadence:
    """由运行元数据推导绩效采样口径。

    区间 Bar Driver 写 strategy_version="intraday"，其权益轨迹是盘中
    采样；日线 Driver 的参数化策略版本由调用方给出，权益轨迹是每交易日
    一个点。推导结果会被 build_result 写进 disclosure 以便审计。
    """
    return (
        PerformanceCadence.INTRADAY
        if metadata.strategy_version == "intraday"
        else PerformanceCadence.DAILY
    )


def build_result(
    metadata: RunMetadata,
    portfolio: Portfolio,
    equity_curve: list[EquityPoint],
    positions: list[PositionSnapshot],
    orders: list[Order],
    fills: list[Fill],
    deviations: list[TargetDeviation],
    exit_events: dict[str, ExitEvent],
    dates: list[int],
    run_id: str,
    *,
    cadence: PerformanceCadence | None = None,
) -> BacktestResult:
    """构建最终回测结果，包含 Trade 和 TradeFillAllocation。

    Args:
        cadence: 权益轨迹的采样口径。None 时由 metadata.strategy_version
            推导（"intraday" → INTRADAY，其余 → DAILY），并把
            最终采用的口径写进 disclosure["performance_cadence"]，
            使口径可审计、不静默。调用方也可以显式传入以覆盖推导结果。

    绩效年化口径（P0-5 / G2-A）：equity_curve 保留**完整**采样路径用于
    盘中分析与盘中回撤；年化收益、年化波动、夏普、换手率则只用日末采样点
    计算（由 compute_metrics 按 cadence 执行聚合，这里不预先丢点）。
    """
    trades, allocations = build_trades(fills, dates, run_id=run_id, orders=orders)
    ledger = list(portfolio.ledger)

    resolved_cadence = cadence if cadence is not None else _cadence_of(metadata)

    from nooshare_core.backtest.domain.metrics import compute_metrics
    metrics = compute_metrics(
        equity_curve,
        fills,
        metadata.config["initial_cash"],
        cadence=resolved_cadence,
    )
    metrics["trade_count"] = float(len(trades))

    result = BacktestResult(
        metadata=metadata,
        equity_curve=equity_curve,
        positions=positions,
        orders=orders,
        fills=fills,
        trades=trades,
        trade_fill_allocations=allocations,
        ledger=ledger,
        costs=CostSummary(
            commission=sum(f.commission for f in fills),
            stamp_duty=sum(f.stamp_duty for f in fills),
            transfer_fee=sum(f.transfer_fee for f in fills),
            slippage=sum(f.slippage for f in fills),
        ),
        metrics=metrics,
        deviations=deviations,
        exit_events=list(exit_events.values()),
    )
    # 采样口径必须可审计：写入 disclosure（metrics 的值类型是 float，放不下字符串）。
    result.disclosure["performance_cadence"] = resolved_cadence.value
    return result


__all__ = [
    "create_order",
    "create_fill",
    "update_order_status",
    "create_exit_event",
    "update_exit_event_status",
    "build_result",
]
