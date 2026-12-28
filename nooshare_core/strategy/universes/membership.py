"""MembershipInterval — 一只证券在历史股票池中的有效区间。

区间是**左闭右开**：``valid_from`` 含当天，``valid_to_exclusive`` 不含当天，
``None`` 表示没有已知结束边界（仍上市）。Dataset 对外暴露的日期范围仍是包含起止
两天的约定；内部一律用左闭右开，这样成员判定和 SQL 都不会在边界上产生歧义。

退市边界的裁决（2026-12-13，用户拍板）：``market.listing.delist_date`` 是摘牌/退市
生效日，**含当日**为成员，即 ``valid_to_exclusive = delist_date + 1 天``。依据是实测：
317 只已退市 stock 中 95 只在 delist_date 当天仍有成交（`last_bar == delist_date`），
188 只更早就停止交易，0 只晚于该日；间隔平均 24 天、最大 406 天。因此把 delist_date
当天排除会真实丢掉可交易样本日，而多出来的成员日在没有 Bar 时天然不产生信号
（可交易性由 Backtest 判定，不由股票池判定）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, timedelta


class MembershipError(ValueError):
    """成员区间非法：无效身份、无效边界或同一证券区间重叠。"""


def _validate_listing_id(listing_id: object) -> str:
    if not isinstance(listing_id, str):
        raise MembershipError(f"listing_id must be a string, got {type(listing_id).__name__}")
    try:
        uuid.UUID(listing_id)
    except ValueError:
        raise MembershipError(
            f"listing_id {listing_id!r} is not a Marketdata Listing UUID"
        ) from None
    return listing_id


@dataclass(frozen=True)
class MembershipInterval:
    """``valid_from <= trade_date < valid_to_exclusive`` 的成员资格。"""

    listing_id: str
    valid_from: date
    valid_to_exclusive: date | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "listing_id", _validate_listing_id(self.listing_id))
        if not isinstance(self.valid_from, date):
            raise MembershipError("valid_from must be a date")
        if self.valid_to_exclusive is not None:
            if not isinstance(self.valid_to_exclusive, date):
                raise MembershipError("valid_to_exclusive must be a date or None")
            if self.valid_from >= self.valid_to_exclusive:
                raise MembershipError(
                    f"empty interval for {self.listing_id}: valid_from "
                    f"{self.valid_from} >= valid_to_exclusive {self.valid_to_exclusive}"
                )

    def contains(self, day: date) -> bool:
        if day < self.valid_from:
            return False
        return self.valid_to_exclusive is None or day < self.valid_to_exclusive

    def clip(self, start: date, end_exclusive: date) -> MembershipInterval | None:
        """与 ``[start, end_exclusive)`` 求交；不相交返回 None。

        裁剪后结束边界一律是具体日期（不再是 None）：Dataset 本身就有明确的
        范围终点，"仍上市"这一事实属于 Listing Fact，不属于某个有界 Dataset。
        """
        if end_exclusive <= start:
            raise MembershipError(f"empty clip range [{start}, {end_exclusive})")
        new_from = max(self.valid_from, start)
        new_to = (
            end_exclusive
            if self.valid_to_exclusive is None
            else min(self.valid_to_exclusive, end_exclusive)
        )
        if new_from >= new_to:
            return None
        if new_from == self.valid_from and new_to == self.valid_to_exclusive:
            return self
        return MembershipInterval(
            listing_id=self.listing_id, valid_from=new_from, valid_to_exclusive=new_to
        )

    def canonical(self) -> tuple[str, str, str | None]:
        """哈希与比较用的规范形态（日期转 ISO 字符串）。"""
        return (
            self.listing_id,
            self.valid_from.isoformat(),
            None if self.valid_to_exclusive is None else self.valid_to_exclusive.isoformat(),
        )


def overlaps(left: MembershipInterval, right: MembershipInterval) -> bool:
    """两个区间是否重叠（相邻不算重叠：a.to == b.from 是可合并的邻接）。"""
    left_end = left.valid_to_exclusive or date.max
    right_end = right.valid_to_exclusive or date.max
    return left.valid_from < right_end and right.valid_from < left_end


def normalize_intervals(
    intervals: list[MembershipInterval] | tuple[MembershipInterval, ...],
) -> tuple[MembershipInterval, ...]:
    """排序 + 合并邻接区间 + 拒绝同一 listing 的重叠区间。

    输出顺序是 ``(listing_id, valid_from)``，因此同样的成员集合无论输入顺序如何
    都得到同一序列、同一个内容哈希。重叠是数据缺陷，必须报错而不是挑一个赢家。
    """
    ordered = sorted(intervals, key=lambda item: (item.listing_id, item.valid_from))
    merged: list[MembershipInterval] = []
    for current in ordered:
        if not merged or merged[-1].listing_id != current.listing_id:
            merged.append(current)
            continue
        previous = merged[-1]
        if overlaps(previous, current):
            raise MembershipError(
                f"overlapping membership intervals for {current.listing_id}: "
                f"[{previous.valid_from}, {previous.valid_to_exclusive}) and "
                f"[{current.valid_from}, {current.valid_to_exclusive})"
            )
        if previous.valid_to_exclusive == current.valid_from:
            # 邻接且语义相同（v1 区间除身份外不携带属性）→ 合并
            merged[-1] = MembershipInterval(
                listing_id=previous.listing_id,
                valid_from=previous.valid_from,
                valid_to_exclusive=current.valid_to_exclusive,
            )
        else:
            merged.append(current)
    return tuple(merged)


def lifecycle_interval(
    listing_id: str, list_date: date, delist_date: date | None
) -> MembershipInterval:
    """把上游生命周期日期翻译成成员区间（退市日含当日，见模块 docstring）。"""
    if delist_date is not None and delist_date < list_date:
        raise MembershipError(
            f"listing {listing_id}: delist_date {delist_date} precedes list_date {list_date}"
        )
    return MembershipInterval(
        listing_id=listing_id,
        valid_from=list_date,
        valid_to_exclusive=None if delist_date is None else delist_date + timedelta(days=1),
    )


__all__ = [
    "MembershipError",
    "MembershipInterval",
    "lifecycle_interval",
    "normalize_intervals",
    "overlaps",
]
