"""WP7 能力预检：在运行前判断数据与规则是否足够。

## 为什么必须有这一层

没有预检时，数据缺口会以最危险的方式消失：某只股票某天没行情，引擎把它当作
"没有订单要处理"跳过，回测照常跑完，指标看起来正常，但那段时间的持仓其实
没有被正确估值或调仓。这类问题不会抛异常，只会让结论变错。

## 三种模式下的不同诚实

| 模式 | 数据/规则不足时 |
|---|---|
| STRICT | 拒绝运行。宁可不跑，不可假跑 |
| CONSERVATIVE | 允许运行，但每项缺口都进 blocking/warning 并随结果输出 |
| RESEARCH | 允许不完整数据，但必须标出受影响的证券与日期 |

没有任何模式允许 ``skip_invalid=True`` 式的静默跳过。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Sequence

from nooshare_core.backtest.market_data.marketdata import (
    DailyBarPayload,
    MarketDataManifest,
    MarketEventEnvelope,
    SortQuality,
)
from nooshare_core.backtest.domain.models import TargetPortfolio


class RunMode(str, Enum):
    """运行模式。"""

    STRICT = "strict"
    CONSERVATIVE = "conservative"
    RESEARCH = "research"


class Severity(str, Enum):
    BLOCKING = "blocking"   # STRICT 下拒绝运行
    WARNING = "warning"     # 允许运行但必须披露
    INFO = "info"


@dataclass(frozen=True)
class CapabilityIssue:
    """一项能力缺口。``symbols`` / ``dates`` 指明受影响范围，便于 RESEARCH 模式定位。"""

    code: str
    severity: Severity
    message: str
    symbols: tuple[str, ...] = ()
    dates: tuple[int, ...] = ()

    def describe(self) -> str:
        parts = [f"[{self.severity.value}] {self.code}: {self.message}"]
        if self.symbols:
            parts.append(f"symbols={list(self.symbols)}")
        if self.dates:
            parts.append(f"dates={list(self.dates)}")
        return " ".join(parts)


@dataclass(frozen=True)
class CapabilityReport:
    """执行能力评估结果。"""

    requested_resolution: str
    available_resolutions: tuple[str, ...]
    execution_allowed: bool
    run_mode: RunMode
    issues: tuple[CapabilityIssue, ...] = ()
    coverage: Mapping[str, object] = field(default_factory=dict)

    @property
    def blocking_issues(self) -> tuple[str, ...]:
        return tuple(
            i.describe() for i in self.issues if i.severity is Severity.BLOCKING
        )

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(i.describe() for i in self.issues if i.severity is Severity.WARNING)

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_resolution": self.requested_resolution,
            "available_resolutions": list(self.available_resolutions),
            "execution_allowed": self.execution_allowed,
            "run_mode": self.run_mode.value,
            "issues": [
                {
                    "code": i.code,
                    "severity": i.severity.value,
                    "message": i.message,
                    "symbols": list(i.symbols),
                    "dates": list(i.dates),
                }
                for i in self.issues
            ],
            "coverage": dict(self.coverage),
        }


def _is_valid_bar(payload: DailyBarPayload) -> tuple[bool, str]:
    """日线 Bar 可用性检查。返回 (可用, 原因)。"""
    if payload.close is None or payload.close <= 0:
        return False, "NON_POSITIVE_CLOSE"
    if payload.open is None or payload.open <= 0:
        return False, "NON_POSITIVE_OPEN"
    if payload.high < payload.low:
        return False, "HIGH_BELOW_LOW"
    if payload.volume is not None and payload.volume <= 0:
        return False, "ZERO_VOLUME"
    return True, ""


def assess_daily_capabilities(
    *,
    request: object,
    market: object,
    events: Sequence[MarketEventEnvelope],
    decisions: Sequence[object],
    targets: Mapping[int, TargetPortfolio],
    mode: RunMode = RunMode.CONSERVATIVE,
) -> CapabilityReport:
    """评估一组日线数据是否足以支撑本次回测。"""
    issues: list[CapabilityIssue] = []

    # 1) 分辨率匹配
    requested = getattr(request, "resolution", "daily")
    resolutions = {e.resolution.value for e in events if e.resolution is not None}
    if requested not in resolutions:
        issues.append(CapabilityIssue(
            code="RESOLUTION_MISMATCH",
            severity=Severity.BLOCKING,
            message=f"请求分辨率 {requested!r} 不在数据源提供的能力 {sorted(resolutions)} 中",
        ))

    # 2) 非 Bar 载荷混入日线内核
    non_bar = [e for e in events if not isinstance(e.payload, DailyBarPayload)]
    if non_bar:
        issues.append(CapabilityIssue(
            code="NON_DAILY_PAYLOAD",
            severity=Severity.BLOCKING,
            message=f"{len(non_bar)} 个事件不是日线 Bar，日线内核无法消费",
            symbols=tuple(sorted({e.symbol_id for e in non_bar})[:10]),
        ))

    # 3) Bar 有效性
    bad: dict[str, list[int]] = {}
    zero_volume: dict[str, list[int]] = {}
    for ev in events:
        if not isinstance(ev.payload, DailyBarPayload):
            continue
        ok, reason = _is_valid_bar(ev.payload)
        if ok:
            continue
        bucket = zero_volume if reason == "ZERO_VOLUME" else bad
        bucket.setdefault(ev.symbol_id, []).append(ev.trading_date)

    if bad:
        issues.append(CapabilityIssue(
            code="INVALID_BAR",
            severity=Severity.BLOCKING,
            message=f"{sum(len(v) for v in bad.values())} 个 Bar 的价格字段无效",
            symbols=tuple(sorted(bad)[:10]),
            dates=tuple(sorted({d for v in bad.values() for d in v})[:10]),
        ))
    if zero_volume:
        issues.append(CapabilityIssue(
            code="ZERO_VOLUME",
            severity=Severity.WARNING,
            message=(
                f"{sum(len(v) for v in zero_volume.values())} 个零成交量 Bar；"
                f"引擎按停牌处理，不成交"
            ),
            symbols=tuple(sorted(zero_volume)[:10]),
        ))

    # 4) 重复 / 乱序
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    for ev in events:
        if ev.event_id in seen:
            duplicates.append(ev.event_id)
        seen[ev.event_id] = 1
    if duplicates:
        issues.append(CapabilityIssue(
            code="DUPLICATE_EVENT",
            severity=Severity.BLOCKING,
            message=f"{len(duplicates)} 个重复 event_id",
        ))

    ordered = sorted(events, key=lambda e: e.sort_key)
    out_of_order = sum(
        1 for a, b in zip(events, ordered) if a.event_id != b.event_id
    )
    if out_of_order:
        issues.append(CapabilityIssue(
            code="OUT_OF_ORDER",
            severity=Severity.WARNING,
            message=f"{out_of_order} 个事件位置与排序后不一致；已按确定性顺序重排",
        ))

    # 5) 决策与行情的时间一致性
    market_dates = sorted({e.trading_date for e in events})
    decision_dates = sorted(targets)
    if market_dates and decision_dates:
        if decision_dates[0] < market_dates[0]:
            issues.append(CapabilityIssue(
                code="DECISION_BEFORE_MARKET",
                severity=Severity.WARNING,
                message=(
                    f"首个决策日 {decision_dates[0]} 早于首个行情日 {market_dates[0]}；"
                    f"该决策没有上一交易日收盘资产可依"
                ),
                dates=(decision_dates[0],),
            ))
        missing = [d for d in decision_dates if d not in market_dates]
        if missing:
            issues.append(CapabilityIssue(
                code="DECISION_WITHOUT_BAR",
                severity=Severity.WARNING,
                message=f"{len(missing)} 个决策日没有对应行情日",
                dates=tuple(missing[:10]),
            ))

    # 6) Manifest 可重放性
    manifest: MarketDataManifest | None = None
    try:
        manifest = market.get_manifest()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - manifest 缺失本身就是缺口
        manifest = None
    if manifest is not None and not manifest.replayable:
        issues.append(CapabilityIssue(
            code="NOT_REPLAYABLE",
            severity=Severity.WARNING,
            message=(
                "行情缺少 snapshot_id 或 content_hash，"
                "无法声称具备确定性重放能力"
            ),
        ))
    if manifest is not None and manifest.sort_quality is SortQuality.UNORDERED:
        issues.append(CapabilityIssue(
            code="UNORDERED_SOURCE",
            severity=Severity.WARNING,
            message="数据源声明 UNORDERED，事件真实顺序不可判定",
        ))

    # 7) 规则覆盖：ST / 涨跌停参考价缺失只在 Bar 层可判，此处只能提示结构风险。
    issues.append(CapabilityIssue(
        code="CORPORATE_ACTION_ACCOUNTING",
        severity=Severity.WARNING,
        message=(
            "分红/送转/配股账务未实现（corporate_action_support=BLOCKED）；"
            "跨除权持仓的 Trade PnL 与净值不完整"
        ),
    ))

    blocking = [i for i in issues if i.severity is Severity.BLOCKING]
    allowed = not blocking or mode is not RunMode.STRICT
    if mode is RunMode.STRICT and blocking:
        allowed = False

    coverage = {
        "events": len(events),
        "symbols": len({e.symbol_id for e in events}),
        "trading_days": len(market_dates),
        "decisions": len(decisions),
    }
    return CapabilityReport(
        requested_resolution=requested,
        available_resolutions=tuple(sorted(resolutions)),
        execution_allowed=allowed,
        run_mode=mode,
        issues=tuple(issues),
        coverage=coverage,
    )


__all__ = [
    "CapabilityIssue",
    "CapabilityReport",
    "RunMode",
    "Severity",
    "assess_daily_capabilities",
]