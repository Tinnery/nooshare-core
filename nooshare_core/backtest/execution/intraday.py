"""WP5 区间 Bar 执行模型：分钟与秒线共用同一套交易生命周期。

## 与日线模型的关系

不是第二套引擎。相同之处：

- 同一个 Portfolio（现金、批次、T+1、账本）
- 同一套 CostModel 与 RuleSet
- 同一套 Order / Fill 身份生成
- 同一个「决策在执行区间开始前可用」的因果约束
- **同一套 Trade / TradeFillAllocation / ExitEvent / BacktestResult 构建**
- **同一个执行内核：kernel.execute_step()**

不同之处仅在**时间刻度**：日线用交易日推进，这里用区间 Bar 推进。
决策发生在区间 N 结束时，执行在区间 N+1 的 Open。

## V0.5 统一执行内核

- Daily 和 TimeBar 都调用 kernel.execute_step() 执行订单
- 本 Driver 只负责时间推进（按区间）和决策收取
- 订单规划、规则判定、成交执行、Trade ID 管理全部在 kernel 中
- 移除内联的 _gate() 和手动订单循环

## 三条不可让步的因果规则

1. **决策只能用已经结束的 Bar**：决策的 available_at 必须 ≥ 所依据 Bar 的
   interval_end。用未结束 Bar 的 Close 做决策，就是消费了未来价格。
2. **成交只能用下一区间的 Open**：不允许用本区间 High/Low/Close 成交——
   那些价格在决策时刻尚未发生。
3. **不得用整段区间的成交量假设区间开始即可成交**：区间 Volume 是整段累计，
   开盘那一刻能成交多少是未知的。本模型成交数量只受现金与持仓约束，
   并明确标注为代理成交。

## 明确不声称的能力

本模型**不还原**盘中队列、集合竞价撮合、部分成交的价格优先级。
它输出的是「按下一区间开盘价的代理成交」，并在结果中标注
execution_model="timebar-open-proxy"。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.domain.metrics import PerformanceCadence
from nooshare_core.backtest.domain.models import (
    BacktestResult,
    Bar,
    ExitEvent,
    RunMetadata,
    TargetDeviation,
    TargetPortfolio,
)
from nooshare_core.backtest.domain.rules import RuleSet
from nooshare_core.backtest.execution.execution import ExecutionConfig
from nooshare_core.backtest.execution.kernel import ExitIntent, create_exit_intent, execute_step
from nooshare_core.backtest.execution.lifecycle import build_result
from nooshare_core.backtest.market_data.clock import require_aware, to_shanghai
from nooshare_core.backtest.market_data.decision import DecisionEvent
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    MarketEventEnvelope,
    TimeBarPayload,
)

EXECUTION_MODEL_ID = "timebar-open-proxy"
EXECUTION_MODEL_VERSION = "3"  # V0.5: 统一执行内核
ENGINE_VERSION = "0.5.0"

#: 本模型明确不支持的能力，随结果输出，禁止下游误以为已具备。
UNSUPPORTED_CAPABILITIES: tuple[str, ...] = (
    "intraday_queue_priority",
    "open_auction_matching",
    "close_auction_matching",
    "partial_fill_price_priority",
    "book_depth_simulation",
)

FILL_POLICY = (
    "TimeBar next-interval open (NEXT_INTERVAL_OPEN); proxy fill with conservative no-fill"
    " at limit-open; Raw close mark-to-market; interval-bar simulated fills;"
    " no intraday queue reconstruction"
)


class TimeBarExecutionError(ValueError):
    """区间 Bar 执行模型使用错误。"""


@dataclass(frozen=True)
class IntervalSlice:
    """一只证券的一个区间 Bar（已校验完整性）。"""

    symbol: str
    exchange: str
    trading_date: int
    interval_start: datetime
    interval_end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    event_id: str

    @property
    def available_at(self) -> datetime:
        return self.interval_end

    def to_bar(self, *, pre_close: float | None = None) -> Bar:
        """映射为 Bar 供规则层复用（规则按开盘状态判定，与日线一致）。"""
        return Bar(
            date=self.trading_date,
            symbol=self.symbol,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
            mark_price=self.close,
            pre_close=pre_close,
            exchange=self.exchange,
        )


def slices_from_events(
    events: Iterable[MarketEventEnvelope],
) -> list[IntervalSlice]:
    """把区间 Bar 事件流转换为有序切片。

    拒绝 PARTIAL Bar：未完成的区间不含可信的 Close/Volume，交给决策层
    等于提前泄露区间末价格。
    """
    out: list[IntervalSlice] = []
    for ev in events:
        payload = ev.payload
        if not isinstance(payload, TimeBarPayload):
            raise TimeBarExecutionError(
                f"{EXECUTION_MODEL_ID} 只接受 TimeBar，得到 {type(payload).__name__}"
                f"（event_id={ev.event_id!r}）"
            )
        if payload.completeness is Completeness.PARTIAL:
            raise TimeBarExecutionError(
                f"拒绝 PARTIAL Bar：event_id={ev.event_id!r}。"
                f"未完成区间不得用于决策或成交"
            )
        out.append(IntervalSlice(
            symbol=ev.symbol_id,
            exchange=ev.exchange,
            trading_date=ev.trading_date,
            interval_start=to_shanghai(payload.interval_start),
            interval_end=to_shanghai(payload.interval_end),
            open=payload.open,
            high=payload.high,
            low=payload.low,
            close=payload.close,
            volume=payload.volume,
            event_id=ev.event_id,
        ))
    out.sort(key=lambda s: (s.trading_date, s.interval_end, s.symbol, s.event_id))
    return out


@dataclass(frozen=True)
class IntradayDecision:
    """盘中决策适配器：转换为统一 DecisionEvent。

    保留用于向后兼容，内部转换为 DecisionEvent。
    """

    decision_id: str
    available_at: datetime
    weights: Mapping[str, float]
    decision_date: int
    version: str = "intraday"
    exit_signals: dict[str, tuple[str, float, float, float, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_aware(self.available_at, field="available_at")
        if not self.decision_id:
            raise TimeBarExecutionError("IntradayDecision.decision_id 不可为空")

    def to_decision_event(self) -> DecisionEvent:
        """转换为统一 DecisionEvent。"""
        tp = TargetPortfolio(
            decision_date=self.decision_date,
            weights=dict(self.weights),
            version=self.version,
            exit_signals=self.exit_signals,
        )
        return DecisionEvent(
            decision_id=self.decision_id,
            decision_timestamp=self.available_at,
            available_at=self.available_at,
            target_portfolio=tp,
            source_id="intraday",
            source_version=self.version,
        )


def _register_decision_effects(
    decision: DecisionEvent,
    *,
    pending_exits: dict[str, ExitIntent],
    trade_ids: dict[str, str],
    exit_events_by_id: dict[str, ExitEvent],
    portfolio: Portfolio,
    run_id: str,
) -> None:
    """完整登记一个决策的退出副作用（有 Bar / 无 Bar 时间点共用）。

    目标组合本身的替换由调用方设置 pending_target；本函数只负责创建
    ExitIntent 与 ExitEvent。统一收取避免「无 Bar 只保存 weights、
    跳过 ExitEvent 创建」的生命周期缺口。
    """
    for symbol, (reason, ref_px, stop_px, take_px, trigger_type) in decision.target_portfolio.exit_signals.items():
        if symbol in pending_exits:
            continue
        trade_id = trade_ids.get(symbol, "")
        shares = portfolio.shares_of(symbol)
        if shares <= 0:
            # 无持仓可退出：不创建退出意图（零股意图会阻断该标的的常规订单）。
            continue
        intent, event = create_exit_intent(
            run_id, trade_id, symbol, reason,
            decision.target_portfolio.decision_date,
            ref_px, stop_px, take_px, shares, trigger_type,
                        available_at=decision.available_at,
        )
        pending_exits[symbol] = intent
        exit_events_by_id[event.exit_event_id] = event


def run_timebar_backtest(
    events: Sequence[MarketEventEnvelope],
    decisions: Sequence[DecisionEvent | IntradayDecision],
    *,
    initial_cash: Decimal = Decimal("1000000"),
    run_id: str = "timebar-run",
    lot: int = 100,
    cost_model: CostModel | None = None,
    rules: RuleSet | None = None,
    pre_closes: Mapping[tuple[int, str], float] | None = None,
) -> BacktestResult:
    """以区间 Bar 推进模拟交易，返回与日线同结构的 BacktestResult。

    推进顺序：按 interval_end 排序。每个区间结束时：

    1. 若有决策在该区间结束时刻可用，登记为待执行目标；
    2. 用**下一个**区间（同证券）的 Open 作为成交价执行待执行目标。

    同一区间内多只证券各自独立推进，共享同一个账户。

    V0.5：使用统一执行内核 kernel.execute_step()，与 Daily Driver 共用同一执行路径。
    """
    # 统一转换为 DecisionEvent
    decision_events: list[DecisionEvent] = []
    for d in decisions:
        if isinstance(d, IntradayDecision):
            decision_events.append(d.to_decision_event())
        elif isinstance(d, DecisionEvent):
            decision_events.append(d)
        else:
            raise TimeBarExecutionError(
                f"决策必须是 DecisionEvent 或 IntradayDecision，得到 {type(d).__name__}"
            )

    # 冲突处理：同一 available_at 多个决策时，按 decision_id 排序取最后一个
    decision_by_available: dict[datetime, DecisionEvent] = {}
    for de in sorted(decision_events, key=lambda e: (e.available_at, e.decision_id)):
        decision_by_available[de.available_at] = de
    decisions = list(decision_by_available.values())

    slices = slices_from_events(events)
    if not slices:
        raise TimeBarExecutionError("没有可用的区间 Bar")

    costs = cost_model or CostModel()
    rule_set = rules or RuleSet()
    exec_config = ExecutionConfig(lot=lot, allow_fractional=False)
    portfolio = Portfolio(cash=D(initial_cash), enable_t_plus_1=rule_set.enable_t_plus_1)
    pre_closes = dict(pre_closes or {})

    # 待执行目标：symbol -> weight（per-symbol 独立维护）
    # 待执行目标：完整 TargetPortfolio（None=无新决策；空 weights=清仓）
    pending_target: TargetPortfolio | None = None
    # 退出意图：symbol -> ExitIntent（kernel 统一结构）
    pending_exits: dict[str, ExitIntent] = {}
    # Trade ID：symbol -> trade_id
    trade_ids: dict[str, str] = {}
    trade_seq = 0
    pending_decision_time: datetime | None = None  # 跟踪待执行决策可用时间

    orders: list = []
    fills: list = []
    equity: list = []
    positions: list = []
    deviations: list = []
    exit_events_by_id: dict[str, ExitEvent] = {}
    exit_attempt_counter: dict[str, int] = {}  # 跟踪每个 symbol 的退出尝试次数

    # 按区间结束时间分组推进
    by_time: dict[datetime, list[IntervalSlice]] = {}
    for s in slices:
        by_time.setdefault(s.interval_end, []).append(s)
    decision_by_time: dict[datetime, list[DecisionEvent]] = {}
    for d in decisions:
        decision_by_time.setdefault(d.available_at, []).append(d)

    all_dates = sorted(set(s.trading_date for s in slices))

    for ts in sorted(set(by_time) | set(decision_by_time)):
        # 获取本时刻的交易日与 Bar（无 Bar 时刻仅收取决策，不执行/盯市）
        current_date = None
        current_bars: dict[str, Bar] = {}
        interval_start_by_symbol: dict[str, datetime] = {}
        for sl in by_time.get(ts, []):
            current_date = sl.trading_date
            current_bars[sl.symbol] = sl.to_bar(
                pre_close=pre_closes.get((sl.trading_date, sl.symbol))
            )
            interval_start_by_symbol[sl.symbol] = sl.interval_start

        # --- 1) 执行上一时刻登记的目标与退出意图（用本时刻区间 Open） ---
        if current_date is not None:
            # P1-3: 逐证券判断 ExitIntent 的时间因果。
            # 只有该证券自己的 Bar.interval_start >= intent.available_at 才可执行；
            # 迟到或无 Bar 的意图保持 pending，绝不提前成交。
            # exit-only 决策（weights={}）同样受此约束——不再因空目标绕过门禁。
            eligible_exits: dict[str, ExitIntent] = {}
            for symbol, ei in pending_exits.items():
                bar_start = interval_start_by_symbol.get(symbol)
                if bar_start is None:
                    continue  # 无该证券 Bar，保持 pending
                if ei.available_at is None or ei.available_at <= bar_start:
                    eligible_exits[symbol] = ei
                # else: 决策晚于该 Bar 开始，保持 pending 到下一时刻

            # 目标的时间因果：检查所有受影响的证券（目标权重 + 当前持仓）。
            # P1-3 修复：空目标清仓和遗漏持仓的 SELL 也受门禁保护。
            can_execute_new_target = True
            if pending_target is not None and pending_decision_time is not None:
                # 收集所有受影响的证券：目标权重中的 + 当前持仓中的
                affected_symbols = set(pending_target.weights) | set(portfolio.positions.keys())
                for symbol in affected_symbols:
                    bar_start = interval_start_by_symbol.get(symbol)
                    if bar_start is not None and pending_decision_time > bar_start:
                        can_execute_new_target = False
                        break

            target_ready = pending_target is not None and can_execute_new_target
            if target_ready or eligible_exits:
                total_asset = portfolio.cash + _book_value(portfolio, pre_closes, current_bars)

                # 调用统一执行内核：只传入满足时间因果的退出意图。
                result = execute_step(
                    portfolio=portfolio,
                    bars=current_bars,
                    pending_target=pending_target if target_ready else None,
                    pending_exits=eligible_exits,
                    trade_ids=trade_ids,
                    trade_seq=trade_seq,
                    exit_events_by_id=exit_events_by_id,
                    run_id=run_id,
                    cost_model=costs,
                    rules=rule_set,
                    execution=exec_config,
                    exec_date=current_date,
                    total_asset=total_asset,
                    timestamp=ts,
                    exit_exclude_symbols=frozenset(pending_exits.keys()),
                    exit_attempt_counter=exit_attempt_counter,
                )

                fills.extend(result.fills)
                orders.extend(result.orders)
                deviations.extend(result.deviations)
                trade_ids = result.updated_trade_ids
                exit_events_by_id = result.updated_exit_events
                trade_seq += result.trade_seq_delta
                exit_attempt_counter = result.updated_exit_attempt_counter

                # 合并 ExitIntent 状态：更新已执行、移除已完成；
                # 迟到/无 Bar 的意图未传入内核，仍原样保留在 pending_exits。
                for symbol, ei in result.updated_pending_exits.items():
                    pending_exits[symbol] = ei
                for symbol in eligible_exits:
                    if symbol not in result.updated_pending_exits:
                        pending_exits.pop(symbol, None)

                if target_ready:
                    pending_target = None
                    pending_decision_time = None

            # --- 2) 结算本时刻：收盘盯市 ---
            snap_bars = {
                sl.symbol: sl.to_bar(pre_close=pre_closes.get((sl.trading_date, sl.symbol)))
                for sl in by_time[ts]
            }
            point, snaps = portfolio.mark(current_date, snap_bars, initial_cash, timestamp=ts)
            equity.append(point)
            positions.extend(snaps)


        # --- 3) 统一收取本时刻决策（有/无 Bar 都完整处理，含 ExitIntent/ExitEvent） ---
        for d in decision_by_time.get(ts, []):
            # 整份替换：None=无新决策；带空 weights 的有效对象=清仓
            pending_target = d.target_portfolio
            pending_decision_time = d.available_at
            _register_decision_effects(
                d,
                pending_exits=pending_exits,
                trade_ids=trade_ids,
                exit_events_by_id=exit_events_by_id,
                portfolio=portfolio,
                run_id=run_id,
            )


    # P2-8: 回测结束仍未执行的目标偏差记录
    if pending_target is not None and pending_target.weights:
        for symbol, weight in pending_target.weights.items():
            deviations.append(TargetDeviation(
                date=all_dates[-1] if all_dates else 0,
                symbol=symbol,
                target_weight=weight,
                target_shares=0,
                filled_shares=0,
                reason="NO_MARKET_DATA_BEFORE_END",
            ))
    
    # 回测结束仍未退出的 ExitEvent 显式留痕
    for ei in pending_exits.values():
        if ei.remaining_shares > 0:
            deviations.append(TargetDeviation(
                date=all_dates[-1] if all_dates else 0,
                symbol=ei.symbol,
                target_weight=0.0,
                target_shares=ei.remaining_shares,
                filled_shares=0,
                reason=f"PENDING_EXIT_{ei.reason}_INCOMPLETE",
            ))
            if ei.exit_event_id in exit_events_by_id:
                old_ee = exit_events_by_id[ei.exit_event_id]
                from dataclasses import replace as _replace
                exit_events_by_id[ei.exit_event_id] = _replace(
                    old_ee, status="abandoned"
                )  # 保留 ExitEvent.timestamp（退出决策触发时间）

    # 构建最终结果
    metadata = RunMetadata(
        run_id=run_id,
        engine_version=ENGINE_VERSION,
        config={
            "initial_cash": initial_cash,
            "lot": lot,
            "allow_fractional": False,
            "commission_bp": costs.commission_bp,
            "stamp_bp": costs.stamp_bp,
            "slippage_bp": costs.slippage_bp,
            "transfer_bp": costs.transfer_bp,
            "enable_t_plus_1": rule_set.enable_t_plus_1,
            "enable_st_filter": rule_set.enable_st_filter,
            "price_convention": "timebar_next_interval_open_proxy",
            "trading_days": len(all_dates),
            "execution_model_id": EXECUTION_MODEL_ID,
            "execution_model_version": EXECUTION_MODEL_VERSION,
            "is_proxy_fill": True,
            "unsupported_capabilities": list(UNSUPPORTED_CAPABILITIES),
        },
        strategy_version="intraday",
        data_version="unknown",
        fill_policy=FILL_POLICY,
    )

    result = build_result(
        metadata, portfolio, equity, positions, orders, fills,
        deviations, exit_events_by_id, all_dates, run_id,
        # 权益轨迹是区间采样（一天多个点）：年化/夏普必须按日末采样计算。
        cadence=PerformanceCadence.INTRADAY,
    )
    # 填充 disclosure 字段（保留 build_result 写入的 performance_cadence）
    result.disclosure.update({
        "execution_model_id": EXECUTION_MODEL_ID,
        "execution_model_version": EXECUTION_MODEL_VERSION,
        "is_proxy_fill": True,
        "price_source": "next interval open (proxy)",
        "unsupported_capabilities": list(UNSUPPORTED_CAPABILITIES),
        "note": "区间Bar代理成交：不还原盘中队列、集合竞价、部分成交价格优先级",
    })
    return result


def _book_value(
    portfolio: Portfolio,
    pre_closes: Mapping[tuple[int, str], float],
    current_bars: dict[str, Bar],
) -> Decimal:
    """持仓按当前已知价格估值（用于目标股数换算）。"""
    total = Decimal("0")
    for symbol, pos in portfolio.positions.items():
        if symbol in current_bars:
            px = current_bars[symbol].open
        else:
            px = portfolio.last_valid_mark.get(symbol)
            if px is None:
                px = pos.avg_cost
        total += px * pos.shares
    return total


__all__ = [
    "EXECUTION_MODEL_ID",
    "EXECUTION_MODEL_VERSION",
    "IntervalSlice",
    "IntradayDecision",
    "TimeBarExecutionError",
    "UNSUPPORTED_CAPABILITIES",
    "run_timebar_backtest",
    "slices_from_events",
]
