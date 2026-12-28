"""UniverseDataset — 有独立身份与内容哈希的不可变历史股票池。

Dataset ID 是身份，``membership_content_hash()`` 是内容完整性证明，两者不能混为一谈：
同样的成员内容可以用新的 Dataset ID 重新发布（例如源数据快照变了但结果相同），
消费方靠哈希判断内容是否一致，靠 ID 引用具体一次发布。

时间语义：第一版只声明 ``valid_time``。上游 ``market.listing`` 没有 known_at /
修订版本链（ORM 明写 "NO write-time columns"），所以本 Dataset 只能证明成员关系
按其有效日期重建，不能证明当时的研究者已经知道后续发生的修订。不得宣称 bitemporal PIT。

成员查询在超出覆盖范围时报错，而不是返回空集：一个静默的空集会被读成"当天没有股票"，
而真相是"这个问题不在本 Dataset 的回答范围内"。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from nooshare_core.strategy.universes.definition import UniverseDefinition
from nooshare_core.strategy.universes.membership import (
    MembershipError,
    MembershipInterval,
    normalize_intervals,
)

TEMPORAL_SEMANTICS_VALID_TIME = "valid_time"


class UniverseCoverageError(ValueError):
    """查询日期超出 Dataset 覆盖范围。"""


def membership_content_hash(
    intervals: Iterable[MembershipInterval],
) -> str:
    """内容哈希的唯一实现：排序后 ``(listing_id, valid_from, valid_to_exclusive)``。

    不含生成时间、不含 Dataset ID、不含来源指纹：同样的成员内容必须得到同样的
    哈希，这样两次独立生成可以互相印证。函数自己排序，因此调用方给什么顺序都
    不影响结果；是否允许重叠由调用方先用 ``normalize_intervals`` 判定——哈希
    不是重叠检测器。
    """
    ordered = sorted(intervals, key=lambda item: (item.listing_id, item.valid_from))
    canonical = json.dumps(
        [list(interval.canonical()) for interval in ordered],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class UniverseDataset:
    """一次生成的不可变结果：范围（含起止）+ 成员区间（左闭右开）+ 来源证据。"""

    dataset_id: str
    definition: UniverseDefinition
    start_date: date
    end_date: date
    intervals: tuple[MembershipInterval, ...]
    source_fingerprints: tuple[dict, ...] = ()
    strategy_repo_commit_hash: str = ""
    temporal_semantics: str = TEMPORAL_SEMANTICS_VALID_TIME
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.dataset_id, str) or not self.dataset_id.strip():
            raise ValueError("dataset_id is required")
        if self.start_date > self.end_date:
            raise ValueError(
                f"start_date {self.start_date} is after end_date {self.end_date}"
            )
        if self.temporal_semantics != TEMPORAL_SEMANTICS_VALID_TIME:
            # 只允许已实现的语义：写一个未实现的标签等于谎报能力。
            raise ValueError(
                f"unsupported temporal_semantics {self.temporal_semantics!r}; "
                f"only {TEMPORAL_SEMANTICS_VALID_TIME!r} is implemented"
            )
        intervals = tuple(self.intervals)
        if not intervals:
            raise MembershipError(
                "an empty UniverseDataset cannot be published: no listing matched "
                "the definition in the requested range"
            )
        # 规范化由 Dataset 自己负责（幂等）：调用方给什么顺序都行，但重叠区间
        # 是数据缺陷，normalize_intervals 会直接拒绝而不是挑一个赢家。
        object.__setattr__(self, "intervals", normalize_intervals(intervals))
        end_exclusive = self.end_date + timedelta(days=1)
        for interval in intervals:
            if interval.valid_from < self.start_date:
                raise MembershipError(
                    f"interval for {interval.listing_id} starts {interval.valid_from}, "
                    f"before the dataset range start {self.start_date}"
                )
            upper = interval.valid_to_exclusive or end_exclusive
            if upper > end_exclusive:
                raise MembershipError(
                    f"interval for {interval.listing_id} ends {interval.valid_to_exclusive}, "
                    f"after the dataset range end {self.end_date} (exclusive {end_exclusive})"
                )

    # --- identity ----------------------------------------------------------

    @property
    def member_interval_count(self) -> int:
        return len(self.intervals)

    @property
    def all_listing_ids(self) -> tuple[str, ...]:
        """范围内出现过的全部成员并集，按 listing_id 排序去重。

        这是 Backtest Runtime 加载行情用的集合，**不是**任何一个交易日的研究成员集合。
        """
        seen: dict[str, None] = {}
        for interval in self.intervals:
            seen.setdefault(interval.listing_id, None)
        return tuple(seen)

    @property
    def distinct_listing_count(self) -> int:
        return len(self.all_listing_ids)

    def membership_content_hash(self) -> str:
        """排序后 (listing_id, valid_from, valid_to_exclusive) 的 SHA-256。"""
        return membership_content_hash(self.intervals)

    # --- membership queries ------------------------------------------------

    def coverage_contains(self, start: date, end: date) -> bool:
        """``[start, end]``（含两端）是否落在本 Dataset 的覆盖范围内。"""
        return self.start_date <= start and end <= self.end_date

    def _require_covered(self, day: date) -> None:
        if not self.start_date <= day <= self.end_date:
            raise UniverseCoverageError(
                f"{day} is outside the dataset coverage "
                f"[{self.start_date}, {self.end_date}]"
            )

    def members_on(self, trade_date: date) -> tuple[str, ...]:
        """某一天的成员，去重并按 listing_id 稳定排序。"""
        self._require_covered(trade_date)
        return tuple(
            interval.listing_id
            for interval in self.intervals
            if interval.contains(trade_date)
        )

    def contains(self, listing_id: str, trade_date: date) -> bool:
        """某只证券在某个交易日是否属于本股票池。

        一只证券可以有多段区间（退市后代码复用、或未来允许的再纳入），所以必须
        检查它的全部区间，不能在第一个匹配的身份上就返回。
        """
        self._require_covered(trade_date)
        return any(
            interval.contains(trade_date)
            for interval in self.intervals
            if interval.listing_id == listing_id
        )


__all__ = [
    "TEMPORAL_SEMANTICS_VALID_TIME",
    "UniverseCoverageError",
    "UniverseDataset",
    "membership_content_hash",
]
