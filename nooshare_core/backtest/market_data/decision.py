"""决策输入契约（WP2）。

回测引擎**不产生策略信号**，也不做选股。它接收策略给出的组合决策意图，
把意图转换为模拟委托。本模块只定义"意图 + 何时可用"的表达方式。

## 为什么需要 DecisionEvent 而不只是 TargetPortfolio

现有 ``TargetPortfolio`` 用 ``decision_date: int``（YYYYMMDD）表达决策日，
这在日线粒度下足够：收盘决策，下一交易日开盘执行。但一旦引入分钟、秒线，
"决策发生在哪个交易日的收盘后"就不再充分——同一天内可以有多个决策时点，
而每个决策时点能看到的行情范围不同。``DecisionEvent`` 用带时区的
``decision_timestamp`` 与独立的 ``available_at`` 补齐这一点。

## available_at 是防前视的第二道闸

引擎只允许在 ``available_at`` 到点之后消费该决策。日线路径下
``available_at = 决策日 15:00 Asia/Shanghai``（收盘后）；若某决策声明在
14:30 可用却参考了当日收盘价，这是策略侧的前视，引擎无法代为校验，
但引擎至少保证自己不把决策提前使用。

## 与旧输入的兼容

``Mapping[int, TargetPortfolio]`` 与策略回调继续可用，由
``daily_decision_events`` 归一化为 ``DecisionEvent``，因此策略仓库不需要
为接口升级同步改造。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Iterator, Mapping, Protocol, runtime_checkable

from nooshare_core.backtest.market_data.clock import require_aware, session_close, trading_date_of
from nooshare_core.backtest.market_data.marketdata import Precision, stable_hash_of
from nooshare_core.backtest.domain.models import TargetPortfolio


class DecisionError(ValueError):
    """决策契约使用错误。"""


@dataclass(frozen=True)
class DecisionEvent:
    """一次可执行的组合决策意图。

    ``target_portfolio`` 沿用现有领域对象（权重、hold 集合、退出信号），
    本层不重新定义目标组合语义——只补充时点与血缘。
    """

    decision_id: str
    decision_timestamp: datetime
    available_at: datetime
    target_portfolio: TargetPortfolio
    source_signal_ids: tuple[str, ...] = ()
    decision_reason: str = ""
    source_version: str = "unknown"
    source_id: str = "unknown"
    timestamp_precision: Precision = Precision.DATE

    def __post_init__(self) -> None:
        if not self.decision_id:
            raise DecisionError("DecisionEvent.decision_id 不可为空：决策身份是订单溯源的起点")
        require_aware(self.decision_timestamp, field="decision_timestamp")
        require_aware(self.available_at, field="available_at")
        if self.available_at < self.decision_timestamp:
            raise DecisionError(
                f"决策 available_at 早于 decision_timestamp，构成前视："
                f"{self.available_at!r} < {self.decision_timestamp!r}"
            )
        if not isinstance(self.target_portfolio, TargetPortfolio):
            raise DecisionError(
                f"target_portfolio 必须是 TargetPortfolio，得到 "
                f"{type(self.target_portfolio).__name__}"
            )

    @property
    def trading_date(self) -> int:
        """决策所属交易日（按 Asia/Shanghai 解释）。"""
        return trading_date_of(self.decision_timestamp)

    @property
    def sort_key(self) -> tuple:
        return (self.available_at, self.decision_id)


@dataclass(frozen=True)
class DecisionManifest:
    """决策来源的血缘描述。"""

    source_id: str
    source_version: str
    start_timestamp: datetime
    end_timestamp: datetime
    timezone: str = "Asia/Shanghai"
    snapshot_id: str | None = None
    content_hash: str | None = None
    decision_count: int | None = None
    strategy_version: str = "unknown"

    def __post_init__(self) -> None:
        require_aware(self.start_timestamp, field="start_timestamp")
        require_aware(self.end_timestamp, field="end_timestamp")
        if self.end_timestamp < self.start_timestamp:
            raise DecisionError("DecisionManifest 的 end_timestamp 早于 start_timestamp")

    @property
    def replayable(self) -> bool:
        return bool(self.snapshot_id) and bool(self.content_hash)


@dataclass(frozen=True)
class DecisionQuery:
    """决策读取条件。"""

    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    trading_dates: frozenset[int] = frozenset()

    def accepts(self, ev: DecisionEvent) -> bool:
        if self.trading_dates and ev.trading_date not in self.trading_dates:
            return False
        if self.start_timestamp is not None and ev.available_at < self.start_timestamp:
            return False
        if self.end_timestamp is not None and ev.available_at >= self.end_timestamp:
            return False
        return True


@runtime_checkable
class DecisionSource(Protocol):
    """统一决策读取接口。"""

    def get_manifest(self) -> DecisionManifest: ...

    def iter_decisions(self, query: DecisionQuery | None = None) -> Iterator[DecisionEvent]: ...


# --------------------------------------------------------------------------
# 适配器：旧输入 → DecisionEvent
# --------------------------------------------------------------------------


def daily_decision_events(
    targets: Mapping[int, TargetPortfolio] | Iterable[TargetPortfolio],
    *,
    source_id: str = "daily-targets",
    source_version: str = "v1",
) -> list[DecisionEvent]:
    """把 ``{decision_date: TargetPortfolio}`` 归一化为 DecisionEvent 列表。

    可用时间固定为决策日收盘（15:00 Asia/Shanghai）：日线目标组合是在当日
    收盘后形成的，早于收盘即为前视。决策身份由决策日与目标内容确定性生成，
    因此同一输入重复调用得到同一批 decision_id。
    """
    items: list[TargetPortfolio]
    if isinstance(targets, Mapping):
        items = [t for _, t in sorted(targets.items(), key=lambda kv: _as_int(kv[0]))]
    else:
        items = list(targets)

    events: list[DecisionEvent] = []
    for tp in items:
        if not isinstance(tp, TargetPortfolio):
            raise DecisionError(
                f"daily_decision_events 只接受 TargetPortfolio，得到 {type(tp).__name__}"
            )
        close_ts = session_close(tp.decision_date)
        did = "decision-" + stable_hash_of({
            "date": tp.decision_date,
            "weights": dict(sorted(tp.weights.items())),
            "hold": sorted(tp.hold),
            "version": tp.version,
            "source": source_id,
            "source_version": source_version,
        })[:24]
        events.append(DecisionEvent(
            decision_id=did,
            decision_timestamp=close_ts,
            available_at=close_ts,
            target_portfolio=tp,
            source_signal_ids=tuple(tp.signal_ids.values()),
            decision_reason="daily target portfolio",
            source_version=source_version,
            source_id=source_id,
            timestamp_precision=Precision.DATE,
        ))
    return events


def decision_events_to_targets(
    events: Iterable[DecisionEvent],
) -> dict[int, TargetPortfolio]:
    """DecisionEvent 列表 → 旧式 ``{decision_date: TargetPortfolio}``。

    同一交易日出现多个决策时明确报错：旧式映射结构**无法**表达一天多决策，
    静默取最后一个会把前一个决策悄悄丢弃。
    """
    out: dict[int, TargetPortfolio] = {}
    for ev in events:
        d = ev.target_portfolio.decision_date
        if d in out:
            raise DecisionError(
                f"同一决策日 {d} 存在多个 DecisionEvent（{out[d].version} 与 "
                f"{ev.target_portfolio.version}）；旧式 {{date: TargetPortfolio}} 无法表达"
                f"一天多决策，请使用 DecisionEvent 序列"
            )
        out[d] = ev.target_portfolio
    return out


def _as_int(value: object) -> int:
    if isinstance(value, int):
        return value
    return int(str(value).replace("-", "").replace("/", ""))


@dataclass(frozen=True)
class StaticDecisionSource:
    """内存决策源。用于测试与本地运行，不依赖外部系统。"""

    events: tuple[DecisionEvent, ...] = ()
    source_id: str = "static-decisions"
    source_version: str = "v1"

    def get_manifest(self) -> DecisionManifest:
        if not self.events:
            raise DecisionError("空决策源无法产出 manifest：缺少时间范围")
        ordered = sorted(self.events, key=lambda e: e.available_at)
        return DecisionManifest(
            source_id=self.source_id,
            source_version=self.source_version,
            start_timestamp=ordered[0].available_at,
            end_timestamp=ordered[-1].available_at,
            snapshot_id="static-" + stable_hash_of(
                [e.decision_id for e in ordered]
            )[:24],
            content_hash=stable_hash_of(
                [(e.decision_id, e.target_portfolio.decision_date,
                  dict(sorted(e.target_portfolio.weights.items()))) for e in ordered]
            ),
            decision_count=len(ordered),
        )

    def iter_decisions(self, query: DecisionQuery | None = None) -> Iterator[DecisionEvent]:
        for ev in sorted(self.events, key=lambda e: e.sort_key):
            if query is None or query.accepts(ev):
                yield ev


__all__ = [
    "DecisionError",
    "DecisionEvent",
    "DecisionManifest",
    "DecisionQuery",
    "DecisionSource",
    "StaticDecisionSource",
    "daily_decision_events",
    "decision_events_to_targets",
]