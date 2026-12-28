"""单一标准执行内核（Canonical Engine）。

事件驱动逐交易日推进，是唯一的回测执行路径。批量运行与性能优化都复用本内核，
不允许因性能理由分叉出另一套成交/记账语义。

时间语义：T 日收盘后的目标组合只在下一交易日（T+1）按开盘价执行。
本内核不产生策略，只忠实执行给出的目标组合。

V0.4 统一执行内核：
- Daily 和 TimeBar 共享同一个执行路径：kernel.execute_step()
- 本 Driver 只负责时间推进（按交易日）和决策收取
- 订单规划、规则判定、成交执行、Trade ID 管理全部在 kernel 中
- ExitIntent 结构统一由 kernel 定义

V0.3 新增：
- Trade ID 在首笔 BUY Fill 时早期建立，通过 PositionView 暴露给策略回调
- ExitEvent 完整身份（run_id + trade_id + decision_date + reason + prices）
- 退出重试机制：止盈/止损触发后持续重试直到完全平仓或回测结束
- 止损优先于止盈（同日同时触发时）
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.domain.corporate_actions import (
    BONUS_AND_CAPITALIZATION,
    CASH_DIVIDEND,
    CorporateActionEvent,
    UnsupportedCorporateActionError,
)
from nooshare_core.backtest.domain.metrics import PerformanceCadence
from nooshare_core.backtest.domain.models import (
    BacktestResult,
    Bar,
    ExitEvent,
    PositionView,
    RunMetadata,
    TargetDeviation,
    TargetPortfolio,
)
from nooshare_core.backtest.domain.rules import RuleSet
from nooshare_core.backtest.execution.execution import ExecutionConfig
from nooshare_core.backtest.execution.kernel import ExitIntent, create_exit_intent, execute_step
from nooshare_core.backtest.execution.lifecycle import build_result


class EngineError(ValueError):
    """统一执行入口的参数错误。"""


FILL_POLICY = (
    "T+1 next-session open (NEXT_OPEN); raw-price execution with conservative no-fill"
    " at limit-open; Raw close mark-to-market; daily OHLC simulated fills;"
    " no intraday queue reconstruction"
)
ENGINE_VERSION = "0.5.0"

# 决策日 -> 目标组合；或逐日决策回调（收盘后调用，返回 None 表示当日无决策）。
# 回调收到的持仓/权益是引擎的真实状态，策略据此表达路径依赖规则（如止盈止损），
# 决策语义仍完全留在策略侧，引擎不判断任何策略规则。
TargetsInput = Mapping[int, TargetPortfolio] | Callable[["DecisionContext"], "TargetPortfolio | None"]


@dataclass(frozen=True)
class DecisionContext:
    """收盘决策时点交给策略的引擎真实状态。

    date 为收盘决策日；positions 为 T+1 口径下的持仓视图
    （first_entry_date/first_entry_price 可用于路径依赖退出规则的建仓基准；
    trade_id 在首笔 BUY Fill 时建立，供策略直接引用）。
    pending_exits 为尚未完成的退出意图列表，策略可据此决定是否继续重试。
    """
    date: int
    bars: Mapping[str, Bar]
    positions: tuple[PositionView, ...]
    cash: Decimal
    total_asset: Decimal
    pending_exits: tuple[PendingExit, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "cash", D(self.cash))
        object.__setattr__(self, "total_asset", D(self.total_asset))


@dataclass(frozen=True)
class PendingExit:
    """尚未完成的退出意图。

    首次触发止盈/止损时创建，后续日期即使没有再次碰到阈值也继续发出 SELL 目标。
    所有重试订单引用同一个 exit_event_id。完全平仓后才结束这项退出意图。
    """
    exit_event_id: str
    trade_id: str
    symbol: str
    reason: str               # STOP_LOSS / TAKE_PROFIT
    decision_date: int        # 首次触发日（T 日收盘判断）
    reference_price: Decimal  # 触发时参考价（建仓价或收盘价）
    stop_price: Decimal       # 止损价（0 表示无止损）
    take_price: Decimal       # 止盈价（0 表示无止盈）
    remaining_shares: int     # 尚未卖出的数量
    trigger_type: str = "gap" # gap=开盘越过 touch=盘中触及


@dataclass(frozen=True)
class EngineConfig:
    initial_cash: Decimal = Decimal("1000000")
    run_id: str = "run"
    strategy_version: str = "unknown"
    data_version: str = "unknown"
    cost_model: CostModel = CostModel()
    rules: RuleSet = RuleSet()
    execution: ExecutionConfig = ExecutionConfig()

    def __post_init__(self) -> None:
        object.__setattr__(self, "initial_cash", D(self.initial_cash))


def _run_daily(
    bars_by_date: Mapping[int, Mapping[str, Bar]],
    targets: TargetsInput,
    config: EngineConfig | None = None,
    corporate_actions: Sequence[CorporateActionEvent] | None = None,
) -> BacktestResult:
    """日线时间推进 Driver（按交易日推进），由统一入口 run() 分发调用。

    bars_by_date: 交易日 -> {symbol: Bar}
    targets: 决策日 -> TargetPortfolio（只能是 bars_by_date 中某个交易日收盘后形成），
             或决策回调 Callable[DecisionContext, TargetPortfolio | None]。
    corporate_actions: 已按每股单位折算的公司行为事件；现金分红在除权日开盘执行
             前入账（按上一收盘持仓），送股/转增/配股在确有持仓时拒绝运行。
    最后一天的决策因没有下一交易日，记为 NO_NEXT_SESSION 差异，不会静默丢弃。
    """
    cfg = config or EngineConfig()
    dates = sorted(bars_by_date)
    actions_by_date: dict[int, list[CorporateActionEvent]] = {}
    for event in corporate_actions or ():
        actions_by_date.setdefault(
            event.ex_date.year * 10000 + event.ex_date.month * 100 + event.ex_date.day,
            [],
        ).append(event)
    dividends_applied = 0
    portfolio = Portfolio(cash=cfg.initial_cash, enable_t_plus_1=cfg.rules.enable_t_plus_1)
    pending: TargetPortfolio | None = None
    last_total_asset = portfolio.cash

    # 退出意图：symbol -> ExitIntent（同一 symbol 同时只维护一个退出意图）
    pending_exits: dict[str, ExitIntent] = {}
    # Trade ID 早期建立：symbol -> trade_id（首笔 BUY Fill 时建立）
    trade_ids: dict[str, str] = {}
    trade_seq = 0

    equity_curve: list = []
    positions: list = []
    orders: list = []
    fills: list = []
    deviations: list = []
    exit_events_by_id: dict[str, ExitEvent] = {}  # 跟踪所有退出事件
    exit_attempt_counter: dict[str, int] = {}  # 跟踪每个 symbol 的退出尝试次数

    for date in dates:
        day_bars = dict(bars_by_date[date])

        # 0) 公司行为：除权日开盘前按上一收盘持仓入账。现金分红增加现金；
        #    送股/转增/配股在确有持仓时拒绝（Host 无权替投资者决定配股，
        #    也不能静默忽略股数变化）。
        for event in actions_by_date.get(date, ()):
            held = portfolio.shares_of(event.listing_id)
            if event.kind == CASH_DIVIDEND:
                if held > 0:
                    portfolio.apply_cash_dividend(
                        date, event.listing_id, event.cash_per_share, held
                    )
                    dividends_applied += 1
                continue
            elif event.kind == BONUS_AND_CAPITALIZATION:
                if held > 0:
                    portfolio.apply_bonus_and_capitalization(
                        listing_id=event.listing_id,
                        shares_per_share=event.shares_per_share,
                        date=date,
                    )
            elif held > 0:
                raise UnsupportedCorporateActionError(
                    f"{event.kind} on {event.ex_date} affects held listing "
                    f"{event.listing_id} ({held} shares); the Host has no "
                    "accounting for share-count changes or rights subscription, "
                    "so the run is refused instead of publishing a wrong result"
                )

        # 1) 先执行上一交易日的决策（T -> T+1），使用上一收盘的总资产定目标股数
        # 即使 pending 为 None，只要有 pending_exits 也要执行退出订单
        if pending is not None or pending_exits:
            result = execute_step(
                portfolio=portfolio,
                bars=day_bars,
                pending_target=pending,
                pending_exits=pending_exits,
                trade_ids=trade_ids,
                trade_seq=trade_seq,
                exit_events_by_id=exit_events_by_id,
                run_id=cfg.run_id,
                cost_model=cfg.cost_model,
                rules=cfg.rules,
                execution=cfg.execution,
                exec_date=date,
                total_asset=last_total_asset,
                exit_attempt_counter=exit_attempt_counter,
            )
            fills.extend(result.fills)
            orders.extend(result.orders)
            deviations.extend(result.deviations)
            pending_exits = result.updated_pending_exits
            trade_ids = result.updated_trade_ids
            exit_events_by_id = result.updated_exit_events
            exit_attempt_counter = result.updated_exit_attempt_counter
            trade_seq += result.trade_seq_delta

        # 2) 收盘盯市
        point, snaps = portfolio.mark(date, day_bars, cfg.initial_cash, timestamp=None)
        equity_curve.append(point)
        positions.extend(snaps)
        last_total_asset = point.total_asset

        # 3) 收盘后接收当日决策，留待下一交易日执行
        if callable(targets):
            # 构造 pending_exits 快照给策略
            exit_snapshots = tuple(
                PendingExit(
                    exit_event_id=ei.exit_event_id,
                    trade_id=ei.trade_id,
                    symbol=ei.symbol,
                    reason=ei.reason,
                    decision_date=ei.decision_date,
                    reference_price=ei.reference_price,
                    stop_price=ei.stop_price,
                    take_price=ei.take_price,
                    remaining_shares=ei.remaining_shares,
                    trigger_type=ei.trigger_type,
                )
                for ei in pending_exits.values()
            )
            ctx = DecisionContext(
                date=date,
                bars=day_bars,
                positions=tuple(portfolio.position_views(date)),
                cash=portfolio.cash,
                total_asset=point.total_asset,
                pending_exits=exit_snapshots,
            )
            pending = targets(ctx)
            # 处理策略返回的退出信号
            if pending and pending.exit_signals:
                for symbol, (reason, ref_px, stop_px, take_px, trigger_type) in pending.exit_signals.items():
                    if symbol not in pending_exits:
                        trade_id = trade_ids.get(symbol, "")
                        shares = portfolio.shares_of(symbol)
                        if shares <= 0:
                            # 无持仓可退出：不创建退出意图。零股意图既不会产生
                            # 订单，又会把该标的永久排除在常规调仓之外。
                            continue
                        intent, event = create_exit_intent(
                            cfg.run_id, trade_id, symbol, reason, date,
                            ref_px, stop_px, take_px, shares, trigger_type,
                        )
                        pending_exits[symbol] = intent
                        exit_events_by_id[event.exit_event_id] = event
        else:
            pending = targets.get(date)
            # 处理静态目标中的退出信号
            if pending and pending.exit_signals:
                for symbol, (reason, ref_px, stop_px, take_px, trigger_type) in pending.exit_signals.items():
                    if symbol not in pending_exits:
                        trade_id = trade_ids.get(symbol, "")
                        shares = portfolio.shares_of(symbol)
                        if shares <= 0:
                            # 无持仓可退出：不创建退出意图。零股意图既不会产生
                            # 订单，又会把该标的永久排除在常规调仓之外。
                            continue
                        intent, event = create_exit_intent(
                            cfg.run_id, trade_id, symbol, reason, date,
                            ref_px, stop_px, take_px, shares, trigger_type,
                        )
                        pending_exits[symbol] = intent
                        exit_events_by_id[event.exit_event_id] = event

    # 最后一日未执行的决策显式留痕（权重目标与显式股数目标都要留痕）
    if pending is not None and dates:
        for symbol in sorted(set(pending.weights) | set(pending.target_shares)):
            deviations.append(TargetDeviation(
                date=dates[-1], symbol=symbol,
                target_weight=pending.weights.get(symbol, 0.0),
                target_shares=pending.target_shares.get(symbol, 0),
                filled_shares=0, reason="NO_NEXT_SESSION",
            ))

    # 回测结束仍未退出的 ExitEvent 显式留痕
    for ei in pending_exits.values():
        if ei.remaining_shares > 0:
            deviations.append(TargetDeviation(
                date=dates[-1] if dates else 0,
                symbol=ei.symbol,
                target_weight=0.0,
                target_shares=ei.remaining_shares,
                filled_shares=0,
                reason=f"PENDING_EXIT_{ei.reason}_INCOMPLETE",
            ))
            # 标记 ExitEvent 为 abandoned
            if ei.exit_event_id in exit_events_by_id:
                old_ee = exit_events_by_id[ei.exit_event_id]
                from dataclasses import replace as _replace
                exit_events_by_id[ei.exit_event_id] = _replace(
                    old_ee, status="abandoned"
                )  # 保留 ExitEvent.timestamp（退出决策触发时间）

    # 统一结果构建（与 TimeBar Driver 共用 build_result）
    metadata = RunMetadata(
        run_id=cfg.run_id,
        engine_version=ENGINE_VERSION,
        config={
            "initial_cash": cfg.initial_cash,
            "lot": cfg.execution.lot,
            "allow_fractional": cfg.execution.allow_fractional,
            "commission_bp": cfg.cost_model.commission_bp,
            "stamp_bp": cfg.cost_model.stamp_bp,
            "slippage_bp": cfg.cost_model.slippage_bp,
            "transfer_bp": cfg.cost_model.transfer_bp,
            "enable_t_plus_1": cfg.rules.enable_t_plus_1,
            "enable_st_filter": cfg.rules.enable_st_filter,
            "price_convention": "raw_execution_raw_mark",
            "trading_days": len(dates),
            "corporate_action_dividends_applied": dividends_applied,
        },
        strategy_version=cfg.strategy_version,
        data_version=cfg.data_version,
        fill_policy=FILL_POLICY,
    )
    return build_result(
        metadata, portfolio, equity_curve, positions, orders, fills,
        deviations, exit_events_by_id, dates, cfg.run_id,
        # 日线 Driver 每交易日一个权益点，天然是日末采样。
        cadence=PerformanceCadence.DAILY,
    )


# ---------------------------------------------------------------------------
# 统一公共执行入口（P1-1）
# ---------------------------------------------------------------------------

def run(
    bars_by_date: Mapping[int, Mapping[str, Bar]] | None = None,
    targets: TargetsInput | None = None,
    config: EngineConfig | None = None,
    *,
    corporate_actions: Sequence[CorporateActionEvent] | None = None,
    resolution: str = "daily",
    events: Sequence | None = None,
    decision_events: Sequence | None = None,
    timebar_config: Mapping[str, object] | None = None,
) -> BacktestResult:
    """统一公共执行入口：按 Resolution 分发到对应时间推进 Driver。

    唯一内核原则（AGENTS.md / backtest-implementation.md §2.1）：
    - 账户账本、订单状态、费用计算只有一份 —— 两个 Driver 都调用
      ``kernel.execute_step()``；
    - 只有时间推进刻度随分辨率变化：日线按交易日（``_run_daily``），
      分钟/秒按区间 Bar（``intraday._run_timebar``）；
    - 本函数是所有回测的唯一公共入口：CLI / API / 测试统一走这里，
      不再直接调用某个分辨率专用 Driver。

    两种调用形态：
    - 旧签名 ``run(bars_by_date, targets, config)`` → 日线 Driver（兼容）；
    - 契约签名 ``run(resolution="minute", events=..., decision_events=...)``
      → 区间 Driver。
    """
    from nooshare_core.backtest.market_data.marketdata import Resolution as _Resolution

    if resolution in ("daily", _Resolution.DAILY.value):
        if bars_by_date is None or targets is None:
            raise EngineError("日线入口需要 bars_by_date 与 targets")
        return _run_daily(bars_by_date, targets, config, corporate_actions)

    if resolution in ("minute", "second", _Resolution.MINUTE.value, _Resolution.SECOND.value):
        if corporate_actions:
            raise EngineError(
                "corporate actions are applied by the daily Driver only; "
                "the interval Driver would silently ignore them"
            )
        if events is None or decision_events is None:
            raise EngineError("区间入口需要 events 与 decision_events")
        from nooshare_core.backtest.execution.intraday import run_timebar_backtest as _timebar_driver
        kwargs = dict(timebar_config or {})
        return _timebar_driver(events, decision_events, **kwargs)

    raise EngineError(
        f"无法执行的分辨率 {resolution!r}；"
        f"仅支持 daily / minute / second（tick 无回测执行路径）"
    )
