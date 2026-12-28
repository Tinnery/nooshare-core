"""G2 Phase 4+6 — Signal→Decision→Backtest 接线驱动（策略层，不改内核）。

为什么需要本驱动：intraday.run_timebar_backtest 只接受**静态** DecisionEvent
序列，而 Phase 6 退出规则是路径依赖的（建仓价/建仓日/停牌日历只能在 Run
中取得）。内核日线 Driver 用回调解决同一问题（engine._run_daily 的
callable targets + DecisionContext）；分钟 Driver 无回调入口，且本轮禁止
改内核 → 本模块**逐条镜像** intraday.py:305-423 的推进语义（同一
kernel.execute_step 唯一执行路径，AGENTS 唯一内核原则），在每个时刻 ts
插入分钟收盘退出评估：

1) 执行上一时刻登记的目标与满足时间因果的退出意图（本区间 Open 成交，
   ExitIntent available_at <= interval_start 门禁，同 intraday P1-3）；
2) 收盘盯市（Raw close，IntervalSlice.to_bar）；
3) **本模块新增**：对刚收盘的每根 Bar 评估退出规则（止盈/止损/最大持有
   交易日），产出该时刻的退出意图；
4) 收取该时刻静态信号决策（Phase 4 映射产物）+ 3) 的退出 → 合成至多一个
   DecisionEvent 效果登记（hold 保护未退出持仓，杜绝静默清仓）。

与内核行为逐项对齐的证据链：
- 空目标整份替换 vs None 不替换：intraday.py:413；
- ExitIntent 被 T+1 拒 → 保留、次区间继续尝试：execute_step 仅在 SELL Fill
  时扣减 remaining_shares（kernel.py:163-186），REJECTED 不删意图，intraday
  合并语义 :395-405 原样保留迟到/未成交意图；
- 永不满足 → 收尾 abandoned + PENDING_EXIT_{reason}_INCOMPLETE deviation
  （intraday.py:433-449，本驱动复用同一段镜像实现）；
- partial/pending 重试复用同一 exit_event_id，不建第二个 Trade
  （_register_decision_effects `if symbol in pending_exits: continue`）。

本轮不跑真实 Run（Phase 7 单独派）；本模块以测试全绿为完成标准。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Mapping, Sequence

from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.market_data.decision import DecisionEvent
from nooshare_core.backtest.execution.intraday import (
    ENGINE_VERSION,
    EXECUTION_MODEL_ID,
    EXECUTION_MODEL_VERSION,
    FILL_POLICY,
    UNSUPPORTED_CAPABILITIES,
    IntervalSlice,
    TimeBarExecutionError,
    slices_from_events,
)
from nooshare_core.backtest.execution.kernel import ExitIntent, create_exit_intent, execute_step
from nooshare_core.backtest.execution.lifecycle import build_result
from nooshare_core.backtest.market_data.marketdata import MarketEventEnvelope, Precision
from nooshare_core.backtest.domain.metrics import PerformanceCadence
from nooshare_core.backtest.domain.models import (
    BacktestResult,
    ExitEvent,
    RunMetadata,
    TargetDeviation,
    TargetPortfolio,
)
from nooshare_core.backtest.domain.rules import RuleSet
from nooshare_core.backtest.execution.execution import ExecutionConfig

from nooshare_core.backtest.market_data.clock import to_shanghai

from .exit_rules import BarClose, ExitDecision, MinuteExitConfig, evaluate_bar_close_exit
from .params import AUCTION_LABELS, SOURCE_ID, SOURCE_VERSION, signal_id


def to_shanghai_min(ts: datetime) -> int:
    local = to_shanghai(ts)
    return local.hour * 60 + local.minute

__all__ = ["G2MinuteRun", "run_g2_minute"]


@dataclass
class G2MinuteRun:
    """运行产物：内核结果 + 策略侧审计轨（signal/exit 分钟身份）。"""

    result: BacktestResult
    exit_audit: list[dict] = field(default_factory=list)
    """每条: {signal_id, symbol, reason, available_at, ref, stop, take,
    trigger_type, holding_days, hit_stop, hit_take}——分钟身份只活在
    Run Artifact（run_signal.signal_date 是 date 列，本轮不改 schema）。"""

    def to_artifact_dict(self) -> dict:
        d = self.result.to_dict()
        d["g2_exit_audit"] = self.exit_audit
        return d


def _merge_decision(
    ts: datetime,
    signal_event: DecisionEvent | None,
    exits: list[ExitDecision],
    held_symbols: Iterable[str],
) -> DecisionEvent | None:
    """同时刻合成至多一个 DecisionEvent（内核按 available_at 整份替换目标，
    多个事件同刻会互相覆盖——intraday.py:267-270 decision_by_available）。

    hold = 当前持仓中「本时刻未被退出接管」的标的（未列入 weights 也不在
    hold 的持仓 = 目标权重 0 = 静默卖出，execution.py:100-111）。
    """
    if signal_event is None and not exits:
        return None  # 缺失 Decision：不生成事件，pending 原样保留
    weights = dict(signal_event.target_portfolio.weights) if signal_event else {}
    exit_signals = {
        e.symbol: e.as_exit_signal_tuple() for e in exits
    }
    hold = frozenset(
        s for s in held_symbols if s not in weights and s not in exit_signals
    )
    tp = TargetPortfolio(
        decision_date=ts.year * 10000 + ts.month * 100 + ts.day,
        weights=weights,
        version=signal_event.target_portfolio.version if signal_event else "g2-minute-exit",
        signal_ids=dict(signal_event.target_portfolio.signal_ids) if signal_event else {},
        hold=hold,
        exit_signals=exit_signals,
    )
    if signal_event is not None and not exits:
        did = signal_event.decision_id
    else:
        import hashlib
        raw = (
            ts.isoformat()
            + "|" + "|".join(sorted(exit_signals))
            + "|" + "|".join(f"{k}={v:.6f}" for k, v in sorted(weights.items()))
        )
        did = "g2-m-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    sids = tuple(signal_event.source_signal_ids) if signal_event else ()
    return DecisionEvent(
        decision_id=did,
        decision_timestamp=ts,
        available_at=ts,
        target_portfolio=tp,
        source_signal_ids=sids,
        decision_reason=(
            signal_event.decision_reason if signal_event else ""
        ) + ("|minute-exit" if exits else ""),
        source_version=SOURCE_VERSION,
        source_id="g2-minute-driver",
        timestamp_precision=(signal_event.timestamp_precision if signal_event else Precision.SECOND),
    )


def run_g2_minute(
    events: Sequence[MarketEventEnvelope],
    signal_decisions: Sequence[DecisionEvent],
    exit_config: MinuteExitConfig,
    *,
    initial_cash: Decimal = Decimal("1000000"),
    run_id: str = "g2-minute-run",
    lot: int = 100,
    cost_model: CostModel | None = None,
    rules: RuleSet | None = None,
    pre_closes: Mapping[tuple[int, str], float] | None = None,
) -> G2MinuteRun:
    """分钟 Run：镜像 intraday 推进 + 每 Bar 收盘退出评估。

    Args:
        events: 适配器产出的 COMPLETE TimeBar 事件流（含盘后桶已在适配器
            层过滤；本驱动再次兜底校验 available_at==interval_end）。
        signal_decisions: Phase 4 映射产物（available_at=真实分钟决策时刻）。
        exit_config: 冻结的退出参数（同一次 Run 全体标的一致）。
        pre_closes: X5-E 日级参考价 {(D_int, symbol): ref}。
    """
    slices: list[IntervalSlice] = slices_from_events(events)
    if not slices:
        raise TimeBarExecutionError("没有可用的区间 Bar")

    costs = cost_model or CostModel()
    rule_set = rules or RuleSet()
    exec_config = ExecutionConfig(lot=lot, allow_fractional=False)
    portfolio = Portfolio(cash=D(initial_cash), enable_t_plus_1=rule_set.enable_t_plus_1)
    pc = dict(pre_closes or {})

    pending_target: TargetPortfolio | None = None
    pending_exits: dict[str, ExitIntent] = {}
    trade_ids: dict[str, str] = {}
    trade_seq = 0
    pending_decision_time: datetime | None = None
    exit_attempt_counter: dict[str, int] = {}

    orders: list = []
    fills: list = []
    equity: list = []
    positions: list = []
    deviations: list = []
    exit_events_by_id: dict[str, ExitEvent] = {}
    exit_audit: list[dict] = []

    # ---- 静态索引 ----
    by_time: dict[datetime, list[IntervalSlice]] = {}
    for s in slices:
        by_time.setdefault(s.interval_end, []).append(s)
    decision_by_time: dict[datetime, list[DecisionEvent]] = {}
    for d in signal_decisions:
        decision_by_time.setdefault(d.available_at, []).append(d)
    # 同刻多信号决策 → 确定性取排序最后一个（与内核 decision_by_available 一致）
    signal_at: dict[datetime, DecisionEvent] = {}
    for ts, ds in decision_by_time.items():
        signal_at[ts] = sorted(ds, key=lambda e: (e.available_at, e.decision_id))[-1]

    # 每标的活跃交易日升序 + 当日末根 Bar 收盘时刻（到期触发时刻）
    active_days: dict[str, list[int]] = {}
    last_ts: dict[tuple[int, str], datetime] = {}
    for s in sorted(slices, key=lambda x: (x.symbol, x.trading_date, x.interval_end)):
        days = active_days.setdefault(s.symbol, [])
        if not days or days[-1] != s.trading_date:
            days.append(s.trading_date)
        # 到期触发时刻 = 当日最后一根**连续竞价** Bar 收盘（排除竞价桶：
        # 其 interval_start 落在 AUCTION_LABELS 上）。14:58 到期决策可当日
        # 用收盘竞价桶 [15:00,15:01) open 成交；竞价桶本身不作到期判定点。
        if to_shanghai_min(s.interval_start) not in AUCTION_LABELS:
            last_ts[(s.trading_date, s.symbol)] = s.interval_end

    all_dates = sorted(set(s.trading_date for s in slices))

    for ts in sorted(set(by_time) | set(decision_by_time)):
        current_bars: dict[str, object] = {}
        interval_start_by_symbol: dict[str, datetime] = {}
        current_date = None
        if ts in by_time:
            current_date = by_time[ts][0].trading_date
            for sl in by_time[ts]:
                current_bars[sl.symbol] = sl.to_bar(
                    pre_close=pc.get((sl.trading_date, sl.symbol))
                )
                interval_start_by_symbol[sl.symbol] = sl.interval_start

        # --- 1) 执行：时间因果门禁与 intraday.py:316-341 逐条一致 ---
        if current_date is not None:
            eligible_exits: dict[str, ExitIntent] = {}
            for symbol, ei in pending_exits.items():
                bar_start = interval_start_by_symbol.get(symbol)
                if bar_start is None:
                    continue
                if ei.available_at is None or ei.available_at <= bar_start:
                    eligible_exits[symbol] = _conservatize_gap(
                        ei, current_bars.get(symbol)
                    )

            can_execute_new_target = True
            if pending_target is not None and pending_decision_time is not None:
                affected = set(pending_target.weights) | set(portfolio.positions.keys())
                for symbol in affected:
                    bar_start = interval_start_by_symbol.get(symbol)
                    if bar_start is not None and pending_decision_time > bar_start:
                        can_execute_new_target = False
                        break

            target_ready = pending_target is not None and can_execute_new_target
            if target_ready or eligible_exits:
                total_asset = portfolio.cash + _book_value(portfolio, current_bars)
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
                for symbol, ei in result.updated_pending_exits.items():
                    pending_exits[symbol] = ei
                for symbol in eligible_exits:
                    if symbol not in result.updated_pending_exits:
                        pending_exits.pop(symbol, None)
                if target_ready:
                    pending_target = None
                    pending_decision_time = None

            # --- 2) 收盘盯市 ---
            snap_bars = {
                sl.symbol: sl.to_bar(pre_close=pc.get((sl.trading_date, sl.symbol)))
                for sl in by_time[ts]
            }
            point, snaps = portfolio.mark(current_date, snap_bars, initial_cash,
                                          timestamp=ts)
            equity.append(point)
            positions.extend(snaps)

        # --- 3) 分钟收盘退出评估（本驱动唯一新增推进逻辑） ---
        exits: list[ExitDecision] = []
        if current_date is not None:
            views = {v.symbol: v for v in portfolio.position_views(current_date)}
            for sl in by_time.get(ts, []):
                v = views.get(sl.symbol)
                if v is None or v.shares <= 0:
                    continue
                if sl.symbol in pending_exits:
                    continue  # 同一退出身份已在途，重试复用，绝不建第二个
                bar = current_bars[sl.symbol]
                ref = v.first_entry_price
                if ref <= 0:
                    raise TimeBarExecutionError(
                        f"{sl.symbol} first_entry_price 非法 {ref}——退出基准缺失"
                    )
                dc = BarClose(
                    symbol=sl.symbol, date=sl.trading_date, ts=ts,
                    open=bar.open, high=bar.high, low=bar.low, close=bar.close,
                    is_last_of_day=(last_ts.get((sl.trading_date, sl.symbol)) == ts),
                )
                e = evaluate_bar_close_exit(
                    dc,
                    entry_date=v.first_entry_date,
                    active_days=active_days[sl.symbol],
                    ref_price=ref,
                    cfg=exit_config,
                )
                if e is not None:
                    exits.append(e)

        # --- 4) 收取决策（静态信号 + 评估出的退出，同刻合并） ---
        sig = signal_at.get(ts)
        held_now = [s for s, p in portfolio.positions.items() if p.shares > 0]
        merged = _merge_decision(ts, sig, exits, held_now)
        if merged is not None:
            pending_target = merged.target_portfolio
            pending_decision_time = merged.available_at
            for e in exits:
                if e.symbol in pending_exits:
                    continue
                tid = trade_ids.get(e.symbol, "")
                shares = portfolio.shares_of(e.symbol)
                intent, ev = create_exit_intent(
                    run_id, tid, e.symbol, e.reason,
                    merged.target_portfolio.decision_date,
                    e.reference_price, e.stop_price, e.take_price,
                    shares, e.trigger_type,
                    available_at=merged.available_at,
                )
                pending_exits[e.symbol] = intent
                exit_events_by_id[ev.exit_event_id] = ev
                exit_audit.append({
                    "signal_id": signal_id(
                        f"exit:{e.reason}", e.symbol, e.signal_ts
                    ),
                    "symbol": e.symbol,
                    "reason": e.reason,
                    "available_at": e.signal_ts.isoformat(),
                    "exit_event_id": ev.exit_event_id,
                    "reference_price": e.reference_price,
                    "stop_price": e.stop_price,
                    "take_price": e.take_price,
                    "trigger_type": e.trigger_type,
                    **{k: v for k, v in e.detail.items()},
                })

    # --- 收尾（镜像 intraday.py:419-449） ---
    if pending_target is not None and pending_target.weights:
        for symbol, weight in pending_target.weights.items():
            deviations.append(TargetDeviation(
                date=all_dates[-1] if all_dates else 0,
                symbol=symbol, target_weight=weight,
                target_shares=0, filled_shares=0,
                reason="NO_MARKET_DATA_BEFORE_END",
            ))
    for ei in pending_exits.values():
        if ei.remaining_shares > 0:
            deviations.append(TargetDeviation(
                date=all_dates[-1] if all_dates else 0,
                symbol=ei.symbol, target_weight=0.0,
                target_shares=ei.remaining_shares, filled_shares=0,
                reason=f"PENDING_EXIT_{ei.reason}_INCOMPLETE",
            ))
            if ei.exit_event_id in exit_events_by_id:
                from dataclasses import replace as _replace
                exit_events_by_id[ei.exit_event_id] = _replace(
                    exit_events_by_id[ei.exit_event_id], status="abandoned"
                )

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
            "exit_params": {
                "take_profit": exit_config.take_profit,
                "stop_loss": exit_config.stop_loss,
                "max_holding_days": exit_config.max_holding_days,
                "per_signal_weight": exit_config.per_signal_weight,
                "holding_counting": "trading_days; entry_day=1; suspended_not_counted",
                "expiry_trigger": "symbol last bar close of expiry day",
                "tie_break": "STOP_LOSS",
                "price_basis": "raw",
            },
            "data_source": SOURCE_ID,
            "data_source_version": SOURCE_VERSION,
        },
        strategy_version="g2-minute",
        data_version=SOURCE_VERSION,
        fill_policy=FILL_POLICY,
    )
    result = build_result(
        metadata, portfolio, equity, positions, orders, fills,
        deviations, exit_events_by_id, all_dates, run_id,
        cadence=PerformanceCadence.INTRADAY,
    )
    result.disclosure.update({
        "execution_model_id": EXECUTION_MODEL_ID,
        "execution_model_version": EXECUTION_MODEL_VERSION,
        "is_proxy_fill": True,
        "price_source": "next interval open (proxy)",
        "unsupported_capabilities": list(UNSUPPORTED_CAPABILITIES),
        "note": (
            "G2 分钟驱动：镜像 intraday 推进 + 策略层分钟退出评估；"
            "内核零修改（kernel.execute_step 唯一执行路径）"
        ),
        "driver": "g2_minute.run_g2_minute",
    })
    return G2MinuteRun(result=result, exit_audit=exit_audit)


def _conservatize_gap(ei: ExitIntent, bar) -> ExitIntent:
    """STOP_LOSS touch 意图遇执行区间开盘跳空穿越（open <= stop）→ 改 gap。

    内核 touch 型不校验 trigger_price ∈ [low, high]（Phase 5 G5-3 行为锁定），
    跳空日按冻结 stop 价成交会**高估**卖出所得（真实 stop-market 成交 ≈ open）。
    改为 gap 后内核以 open 成交（更保守、更真实）。exit_event_id/引用价不变
    ——partial/pending 重试复用同一退出身份，不建第二个 Trade。
    TAKE_PROFIT 无需转换：open > take 时 touch 按 take 成交反而是保守口径。
    """
    from dataclasses import replace as _replace
    if (
        ei.reason == "STOP_LOSS" and ei.trigger_type == "touch"
        and bar is not None and ei.stop_price > 0 and bar.open <= ei.stop_price
    ):
        return _replace(ei, trigger_type="gap")
    return ei


def _book_value(portfolio: Portfolio, current_bars: dict) -> Decimal:
    """持仓估值（目标股数换算基准），镜像 intraday._book_value。"""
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
