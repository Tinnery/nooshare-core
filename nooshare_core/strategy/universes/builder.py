"""Builder — Definition + Listing Facts + 请求区间 → 成员区间。

纯领域计算：不连 PostgreSQL、不依赖 Typer、不依赖 Backtest Runtime。输入是 DTO
（``ListingFact``，由 ``infrastructure/universe_source.py`` 从权威身份产品映射而来），
输出是区间与**排除清单**，因此每条规则都可以手算测试。

排除必须被报告，不能被静默丢弃：一只证券因为类别不符、交易所不符、缺上市日期或
与请求范围不相交而落选，是四种不同的事实，混在一起就看不出数据缺口在哪。

确定性：相同的 Definition + 相同的 Listing Facts + 相同的起止日期 + 相同的
``BUILDER_SEMANTICS_VERSION`` 必须产生完全相同的区间序列与内容哈希，且与输入顺序无关。
重复的 Listing Fact 是数据缺陷，直接拒绝，不做静默覆盖。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from nooshare_core.strategy.universes.definition import UniverseDefinition
from nooshare_core.strategy.universes.membership import (
    MembershipError,
    MembershipInterval,
    lifecycle_interval,
    normalize_intervals,
)

BUILDER_SEMANTICS_VERSION = "1"
"""成员计算语义版本。边界规则（如退市日是否含当日）变更时必须递增。"""

EXCLUDE_ASSET_CLASS = "asset_class_not_in_definition"
EXCLUDE_EXCHANGE = "exchange_not_in_definition"
EXCLUDE_MISSING_LIST_DATE = "missing_list_date"
EXCLUDE_INVALID_LIFECYCLE = "invalid_lifecycle_dates"
EXCLUDE_OUTSIDE_RANGE = "outside_requested_range"
EXCLUDE_REASONS = (
    EXCLUDE_ASSET_CLASS,
    EXCLUDE_EXCHANGE,
    EXCLUDE_MISSING_LIST_DATE,
    EXCLUDE_INVALID_LIFECYCLE,
    EXCLUDE_OUTSIDE_RANGE,
)


class UniverseBuildError(ValueError):
    """输入本身非法（重复事实、空定义、倒置区间），不是"某只证券落选"。"""


@dataclass(frozen=True)
class ListingFact:
    """权威证券身份产品的一行，映射为领域 DTO。

    字段语义按 G0 审计（pro ``nooshare_dev``，2026-12-13）：
      * ``list_date``  首个交易日（5539 只中 3978 只与首根日线一致，1526 只的偏差
        全部由日线覆盖起点 2008-01-02 解释）；已知例外：重组/更名会使该字段记录
        身份起始日晚于实际行情起点（sz302132）。
      * ``delist_date``  摘牌/退市生效日，**不是**最后交易日（实测 0 只晚于最后
        一根日线，95 只当日仍有成交，间隔最大 406 天）。
    """

    listing_id: str
    asset_class: str
    exchange: str
    list_date: date | None
    delist_date: date | None = None


@dataclass(frozen=True)
class Exclusion:
    """一只证券被排除的事实与原因。"""

    listing_id: str
    reason: str


@dataclass(frozen=True)
class BuildResult:
    """Builder 的输出：成员区间 + 排除清单 + 语义版本。"""

    intervals: tuple[MembershipInterval, ...]
    exclusions: tuple[Exclusion, ...]
    builder_semantics_version: str = BUILDER_SEMANTICS_VERSION
    requested_start: date | None = None
    requested_end: date | None = None

    @property
    def considered_count(self) -> int:
        """参与判定的证券数（入选 + 排除），用于核对源数据是否被完整处理。"""
        return len(self.intervals) + len(self.exclusions)

    def exclusion_counts(self) -> dict[str, int]:
        """按原因统计排除数量，写入 Dataset 元数据以供审计。"""
        counts = {reason: 0 for reason in EXCLUDE_REASONS}
        for exclusion in self.exclusions:
            counts[exclusion.reason] = counts.get(exclusion.reason, 0) + 1
        return {reason: count for reason, count in counts.items() if count}


def _validate_fact(fact: ListingFact) -> None:
    if not isinstance(fact.listing_id, str):
        raise UniverseBuildError(
            f"listing_id must be a string, got {type(fact.listing_id).__name__}"
        )
    try:
        uuid.UUID(fact.listing_id)
    except ValueError:
        raise UniverseBuildError(
            f"listing_id {fact.listing_id!r} is not a Marketdata Listing UUID"
        ) from None


def build_membership(
    definition: UniverseDefinition,
    facts: Iterable[ListingFact],
    start_date: date,
    end_date: date,
) -> BuildResult:
    """计算 ``[start_date, end_date]``（含两端）内的成员区间。

    每只证券的判定顺序是固定的，因此排除原因唯一：类别 → 交易所 → 上市日期 →
    生命周期合法性 → 与请求范围求交。
    """
    if start_date > end_date:
        raise UniverseBuildError(
            f"start_date {start_date} is after end_date {end_date}"
        )

    materialized: Sequence[ListingFact] = tuple(facts)
    seen: set[str] = set()
    for fact in materialized:
        _validate_fact(fact)
        if fact.listing_id in seen:
            raise UniverseBuildError(
                f"duplicate ListingFact for {fact.listing_id}: conflicting lifecycle "
                "data must be resolved upstream, not overwritten here"
            )
        seen.add(fact.listing_id)

    end_exclusive = end_date + timedelta(days=1)
    intervals: list[MembershipInterval] = []
    exclusions: list[Exclusion] = []

    for fact in materialized:
        if fact.asset_class not in definition.asset_classes:
            exclusions.append(Exclusion(fact.listing_id, EXCLUDE_ASSET_CLASS))
            continue
        if fact.exchange not in definition.exchanges:
            exclusions.append(Exclusion(fact.listing_id, EXCLUDE_EXCHANGE))
            continue
        if fact.list_date is None:
            # 缺生命周期事实：报告，不用首根日线或别的代理值伪造一个上市日。
            exclusions.append(Exclusion(fact.listing_id, EXCLUDE_MISSING_LIST_DATE))
            continue
        try:
            interval = lifecycle_interval(
                fact.listing_id, fact.list_date, fact.delist_date
            )
        except MembershipError:
            exclusions.append(Exclusion(fact.listing_id, EXCLUDE_INVALID_LIFECYCLE))
            continue
        clipped = interval.clip(start_date, end_exclusive)
        if clipped is None:
            exclusions.append(Exclusion(fact.listing_id, EXCLUDE_OUTSIDE_RANGE))
            continue
        intervals.append(clipped)

    return BuildResult(
        intervals=normalize_intervals(intervals),
        exclusions=tuple(sorted(exclusions, key=lambda item: (item.reason, item.listing_id))),
        requested_start=start_date,
        requested_end=end_date,
    )


__all__ = [
    "BUILDER_SEMANTICS_VERSION",
    "EXCLUDE_ASSET_CLASS",
    "EXCLUDE_EXCHANGE",
    "EXCLUDE_INVALID_LIFECYCLE",
    "EXCLUDE_MISSING_LIST_DATE",
    "EXCLUDE_OUTSIDE_RANGE",
    "EXCLUDE_REASONS",
    "BuildResult",
    "Exclusion",
    "ListingFact",
    "UniverseBuildError",
    "build_membership",
]
