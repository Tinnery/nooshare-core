"""MembershipInterval：左闭右开边界、退市日含当日、裁剪、合并与重叠拒绝。

退市边界是 2026-12-13 的用户裁决（含当日），这里用断言把它钉住：如果将来有人改成
不含当日，测试必须失败，而不是让研究样本静默少掉一个真实交易日。
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from nooshare_core.strategy.universes.membership import (
    MembershipError,
    MembershipInterval,
    lifecycle_interval,
    normalize_intervals,
    overlaps,
)

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
D = date(2020, 1, 1)


def _interval(listing=L1, start=D, end=None) -> MembershipInterval:
    return MembershipInterval(listing_id=listing, valid_from=start, valid_to_exclusive=end)


# --- interval semantics ----------------------------------------------------


def test_interval_is_closed_at_start_and_open_at_end():
    interval = _interval(start=D, end=D + timedelta(days=10))
    assert interval.contains(D)
    assert interval.contains(D + timedelta(days=9))
    assert not interval.contains(D + timedelta(days=10))
    assert not interval.contains(D - timedelta(days=1))


def test_an_open_ended_interval_has_no_known_end():
    assert _interval(start=D, end=None).contains(date(2099, 1, 1))


def test_an_empty_interval_is_refused():
    with pytest.raises(MembershipError, match="empty interval"):
        _interval(start=D, end=D)
    with pytest.raises(MembershipError, match="empty interval"):
        _interval(start=D, end=D - timedelta(days=1))


def test_listing_identity_must_be_a_uuid():
    with pytest.raises(MembershipError, match="not a Marketdata Listing UUID"):
        MembershipInterval(listing_id="sh600004", valid_from=D)
    with pytest.raises(MembershipError, match="must be a string"):
        MembershipInterval(listing_id=uuid.UUID(int=1), valid_from=D)


def test_valid_from_must_be_a_date():
    with pytest.raises(MembershipError, match="valid_from must be a date"):
        MembershipInterval(listing_id=L1, valid_from="2020-01-01")


# --- lifecycle translation (the delist-date ruling) ------------------------


def test_a_still_listed_security_has_an_open_ended_interval():
    interval = lifecycle_interval(L1, date(2010, 5, 10), None)
    assert interval.valid_from == date(2010, 5, 10)
    assert interval.valid_to_exclusive is None


def test_the_delist_day_itself_is_still_a_member_day():
    """裁决：delist_date 含当日 -> valid_to_exclusive = delist_date + 1 天。

    依据：317 只已退市 stock 中 95 只在 delist_date 当天仍有成交，排除当日会真实
    丢掉可交易样本日。
    """
    interval = lifecycle_interval(L1, date(2010, 5, 10), date(2022, 8, 15))
    assert interval.valid_to_exclusive == date(2022, 8, 16)
    assert interval.contains(date(2022, 8, 15))
    assert not interval.contains(date(2022, 8, 16))


def test_a_security_delisted_on_its_listing_day_is_a_one_day_member():
    interval = lifecycle_interval(L1, D, D)
    assert interval.valid_from == D
    assert interval.valid_to_exclusive == D + timedelta(days=1)
    assert interval.contains(D)


def test_delist_before_list_is_refused():
    with pytest.raises(MembershipError, match="precedes list_date"):
        lifecycle_interval(L1, date(2020, 1, 2), date(2020, 1, 1))


# --- clipping --------------------------------------------------------------


def test_clip_takes_the_intersection():
    interval = _interval(start=date(2010, 1, 1), end=date(2030, 1, 1))
    clipped = interval.clip(date(2020, 1, 1), date(2025, 1, 1))
    assert (clipped.valid_from, clipped.valid_to_exclusive) == (
        date(2020, 1, 1),
        date(2025, 1, 1),
    )


def test_clip_keeps_an_untouched_interval_identical():
    interval = _interval(start=date(2020, 1, 1), end=date(2021, 1, 1))
    assert interval.clip(date(2019, 1, 1), date(2022, 1, 1)) is interval


def test_clip_of_an_open_ended_interval_ends_at_the_range_end():
    clipped = _interval(start=date(2010, 1, 1), end=None).clip(
        date(2020, 1, 1), date(2025, 1, 1)
    )
    assert clipped.valid_to_exclusive == date(2025, 1, 1)


@pytest.mark.parametrize(
    "start, end",
    [(date(2030, 1, 1), date(2031, 1, 1)), (date(2000, 1, 1), date(2009, 1, 1))],
)
def test_clip_returns_none_when_disjoint(start, end):
    interval = _interval(start=date(2010, 1, 1), end=date(2020, 1, 1))
    assert interval.clip(start, end) is None


def test_touching_the_range_end_exclusively_is_disjoint():
    # 区间在 2020-01-01 结束（不含），请求范围从 2020-01-01 开始 -> 无交集
    interval = _interval(start=date(2010, 1, 1), end=date(2020, 1, 1))
    assert interval.clip(date(2020, 1, 1), date(2025, 1, 1)) is None


def test_an_empty_clip_range_is_refused():
    with pytest.raises(MembershipError, match="empty clip range"):
        _interval().clip(date(2020, 1, 1), date(2020, 1, 1))


# --- overlap detection and normalization -----------------------------------


def test_adjacent_intervals_do_not_overlap():
    left = _interval(start=D, end=D + timedelta(days=5))
    right = _interval(start=D + timedelta(days=5), end=D + timedelta(days=9))
    assert not overlaps(left, right)


def test_overlapping_intervals_are_detected():
    left = _interval(start=D, end=D + timedelta(days=5))
    right = _interval(start=D + timedelta(days=4), end=D + timedelta(days=9))
    assert overlaps(left, right)


def test_an_open_ended_interval_overlaps_anything_later():
    assert overlaps(_interval(start=D, end=None), _interval(start=D + timedelta(days=100)))


def test_normalize_sorts_by_listing_then_start():
    shuffled = [
        _interval(listing=L2, start=D),
        _interval(listing=L1, start=D + timedelta(days=5), end=D + timedelta(days=9)),
        _interval(listing=L1, start=D, end=D + timedelta(days=3)),
    ]
    normalized = normalize_intervals(shuffled)
    assert [(i.listing_id, i.valid_from) for i in normalized] == [
        (L1, D),
        (L1, D + timedelta(days=5)),
        (L2, D),
    ]


def test_normalize_merges_adjacent_intervals_of_the_same_listing():
    normalized = normalize_intervals(
        [
            _interval(start=D + timedelta(days=3), end=D + timedelta(days=6)),
            _interval(start=D, end=D + timedelta(days=3)),
        ]
    )
    assert len(normalized) == 1
    assert normalized[0].valid_from == D
    assert normalized[0].valid_to_exclusive == D + timedelta(days=6)


def test_normalize_refuses_overlapping_intervals_of_the_same_listing():
    with pytest.raises(MembershipError, match="overlapping membership intervals"):
        normalize_intervals(
            [
                _interval(start=D, end=D + timedelta(days=6)),
                _interval(start=D + timedelta(days=3), end=D + timedelta(days=9)),
            ]
        )


def test_normalize_never_merges_across_listings():
    normalized = normalize_intervals(
        [
            _interval(listing=L1, start=D, end=D + timedelta(days=3)),
            _interval(listing=L2, start=D + timedelta(days=3), end=D + timedelta(days=6)),
        ]
    )
    assert len(normalized) == 2


def test_canonical_form_is_stable_text():
    assert _interval(start=D, end=D + timedelta(days=1)).canonical() == (
        L1,
        "2020-01-01",
        "2020-01-02",
    )
    assert _interval(start=D, end=None).canonical() == (L1, "2020-01-01", None)
