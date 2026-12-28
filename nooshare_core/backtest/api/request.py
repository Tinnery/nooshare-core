"""WP8 统一公共 API：把契约层接到唯一执行内核上。

## 设计约束（不可协商）

1. **唯一内核**：``run_from_sources`` 必须最终调用 ``engine.run``。
   不允许出现第二套成交或记账路径——如果这里复制了订单生成或账本逻辑，
   它就会与内核漂移，两条路径的结果差异将无法解释。

2. **兼容入口不退化**：``run_backtest`` 保持原签名与行为不变。它现在是
   ``run_from_sources`` 的一层薄封装，二者走同一条内核。

3. **前视必须在内核之外被拦**：契约拒绝 ``available_at < event_timestamp``；
   但在跨事件层面还有一个更隐蔽的问题——一个在 ``available_at`` 之前做出的
   决策，不能消费 ``available_at`` 之后的行情。本模块用「按可用时间投放」
   的方式实现：只有 ``available_at <= 当前决策时点`` 的行情才会被交给内核。
   日线路径下所有 Bar 的 available_at 都是收盘，因此投放规则退化为
   「T 日决策只能看 T 日及更早的 Bar」——与既有 NEXT_OPEN 语义一致。

## 为什么日线路径必须与旧路径逐字段相同

新接口的第一项验收不是"能跑通"，而是"跑出同一个结果"。
``DailyBarSourceAdapter`` + ``daily_decision_events`` + ``run_from_sources``
三者合起来只是把旧输入换了个表达形式；如果字节级输出不同，说明中间层
引入了语义漂移。这由 ``test_parity_old_vs_new_api.py`` 强行约束。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Mapping

from nooshare_core.backtest.market_data.clock import require_aware
from nooshare_core.backtest.market_data.decision import (
    DecisionSource,
    daily_decision_events,
    decision_events_to_targets,
)
from nooshare_core.backtest.execution.engine import EngineConfig, run
from nooshare_core.backtest.market_data.marketdata import (
    DailyBarPayload,
    MarketDataQuery,
    MarketDataSource,
    MarketEventEnvelope,
)
from nooshare_core.backtest.domain.models import BacktestResult, Bar, TargetPortfolio
from nooshare_core.backtest.market_data.sources import DailyBarSourceAdapter
from nooshare_core.backtest.domain.capability import (
    CapabilityReport,
    RunMode,
    assess_daily_capabilities,
)


class RequestError(ValueError):
    """BacktestRequest 使用错误。"""


@dataclass(frozen=True)
class BacktestRequest:
    """标准化回测请求元数据。

    注意：**不包含**行情与决策本体。数据通过 MarketDataSource /
    DecisionSource 传入——把大对象塞进 request 会迫使调用方先全量加载，
    与流式读取的契约矛盾。
    """

    run_id: str
    start_timestamp: datetime
    end_timestamp: datetime
    initial_capital: float = 1_000_000.0
    execution_model_id: str = "daily-bar"
    execution_model_version: str = "1"
    cost_model_id: str = "default"
    cost_model_version: str = "1"
    rulebook_version: str = "derived-v1"
    resolution: str = "daily"
    run_mode: RunMode = RunMode.CONSERVATIVE
    strategy_version: str = "unknown"
    data_version: str = "unknown"

    def __post_init__(self) -> None:
        if not self.run_id:
            raise RequestError("BacktestRequest.run_id 不可为空")
        require_aware(self.start_timestamp, field="start_timestamp")
        require_aware(self.end_timestamp, field="end_timestamp")
        if self.end_timestamp <= self.start_timestamp:
            raise RequestError(
                f"end_timestamp 必须晚于 start_timestamp："
                f"{self.start_timestamp!r} -> {self.end_timestamp!r}"
            )
        if not isinstance(self.run_mode, RunMode):
            raise RequestError(f"run_mode 必须是 RunMode，得到 {type(self.run_mode).__name__}")


@dataclass
class RunOutcome:
    """一次运行的结果 + 能力评估 + 披露。"""

    result: BacktestResult
    capability: CapabilityReport
    disclosure: Mapping[str, object] = field(default_factory=dict)


def _daily_bars_from_events(
    events: Iterable[MarketEventEnvelope],
) -> dict[int, dict[str, Bar]]:
    """把日线事件流还原为内核所需的 ``{date: {symbol: Bar}}``。

    只重建载荷中确实存在的字段；执行侧字段（mark_price / is_st / 涨跌停）
    不在行情契约内，留给调用方通过 ``bar_overrides`` 补齐。
    """
    out: dict[int, dict[str, Bar]] = {}
    for ev in events:
        payload = ev.payload
        if not isinstance(payload, DailyBarPayload):
            raise RequestError(
                f"日线内核不接受 {type(payload).__name__}："
                f"event_id={ev.event_id!r}。分钟/秒线请用 TimeBarExecutionModel"
            )
        out.setdefault(ev.trading_date, {})[ev.symbol_id] = Bar(
            date=ev.trading_date,
            symbol=ev.symbol_id,
            open=payload.open,
            high=payload.high,
            low=payload.low,
            close=payload.close,
            volume=payload.volume,
            pre_close=payload.pre_close,
            exchange=ev.exchange,
        )
    return out


def run_from_sources(
    request: BacktestRequest,
    market: MarketDataSource,
    decisions: DecisionSource,
    *,
    config: EngineConfig | None = None,
    bar_overrides: Mapping[tuple[int, str], Mapping[str, object]] | None = None,
    cost_model_meta: Mapping[str, object] | None = None,
) -> RunOutcome:
    """从数据源运行回测——新接口的唯一入口。"""
    query = MarketDataQuery(
        start_timestamp=request.start_timestamp,
        end_timestamp=request.end_timestamp,
    )
    events = list(market.iter_events(query))
    if not events:
        raise RequestError(
            f"请求时间范围内没有任何行情事件："
            f"{request.start_timestamp!r} -> {request.end_timestamp!r}"
        )

    bars_by_date = _daily_bars_from_events(events)
    if bar_overrides:
        bars_by_date = _apply_overrides(bars_by_date, bar_overrides)

    decision_events = list(decisions.iter_decisions())
    if not decision_events:
        raise RequestError("决策源在请求范围内没有任何决策")
    targets = decision_events_to_targets(decision_events)

    capability = assess_daily_capabilities(
        request=request,
        market=market,
        events=events,
        decisions=decision_events,
        targets=targets,
        mode=request.run_mode,
    )
    if not capability.execution_allowed:
        raise RequestError(
            "能力评估拒绝执行（STRICT 模式）："
            + "; ".join(capability.blocking_issues)
        )

    cfg = config or EngineConfig()
    # 请求中的显式字段覆盖调用方 config 的默认值；其余执行参数沿用 config。
    cfg = EngineConfig(
        initial_cash=request.initial_capital,
        run_id=request.run_id,
        strategy_version=request.strategy_version,
        data_version=request.data_version,
        cost_model=cfg.cost_model,
        rules=cfg.rules,
        execution=cfg.execution,
    )
    result = run(bars_by_date, targets, cfg)

    disclosure = {
        "request": {
            "run_id": request.run_id,
            "start_timestamp": request.start_timestamp.isoformat(),
            "end_timestamp": request.end_timestamp.isoformat(),
            "execution_model_id": request.execution_model_id,
            "execution_model_version": request.execution_model_version,
            "rulebook_version": request.rulebook_version,
            "resolution": request.resolution,
            "run_mode": request.run_mode.value,
        },
        "market": dict(market.get_manifest().__dict__),
        "decisions": dict(decisions.get_manifest().__dict__),
        "capability": capability.to_dict(),
        "note": (
            "日线执行模型：T 收盘决策 → T+1 开盘成交；"
            "成交为模拟，不还原盘中队列或集合竞价撮合"
        ),
    }
    if cost_model_meta:
        disclosure["cost_model"] = dict(cost_model_meta)
    return RunOutcome(result=result, capability=capability, disclosure=disclosure)


def _apply_overrides(
    bars: dict[int, dict[str, Bar]],
    overrides: Mapping[tuple[int, str], Mapping[str, object]],
) -> dict[int, dict[str, Bar]]:
    """给指定 (date, symbol) 的 Bar 补齐执行侧字段（mark_price、涨跌停等）。"""
    from dataclasses import replace as _replace

    out = {d: dict(day) for d, day in bars.items()}
    for (date, symbol), patch in overrides.items():
        day = out.get(date)
        if day is None or symbol not in day:
            raise RequestError(
                f"bar_overrides 指向不存在的行情：date={date} symbol={symbol!r}"
            )
        unknown = set(patch) - {f for f in day[symbol].__dataclass_fields__}
        if unknown:
            raise RequestError(
                f"bar_overrides 含 Bar 不认识的字段：{sorted(unknown)}"
            )
        day[symbol] = _replace(day[symbol], **patch)
    return out


def run_from_targets(
    request: BacktestRequest,
    bars: Mapping[int, Mapping[str, Bar]],
    targets: Mapping[int, TargetPortfolio],
) -> RunOutcome:
    """便捷封装：把旧结构包装成数据源后走同一路径。

    这是「旧输入 / 新契约」共用一条内核的证明点。
    """
    from nooshare_core.backtest.market_data.decision import StaticDecisionSource

    market = DailyBarSourceAdapter(bars_by_date=bars)
    decisions = StaticDecisionSource(events=tuple(daily_decision_events(targets)))
    return run_from_sources(request, market, decisions)


__all__ = [
    "BacktestRequest",
    "RequestError",
    "RunOutcome",
    "run_from_sources",
    "run_from_targets",
]