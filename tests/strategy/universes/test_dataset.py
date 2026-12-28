"""UniverseDataset：逐日成员查询、覆盖范围守卫、内容哈希（D-T01..D-T07）。

关键语义：超出覆盖范围的查询必须报错而不是返回空集——空集会被读成"当天没有成员"，
而真相是"这个问题不在本 Dataset 的回答范围内"。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import pytest

from nooshare_core.strategy.universes.dataset import (
    TEMPORAL_SEMANTICS_VALID_TIME,
    UniverseCoverageError,
    UniverseDataset,
)
from nooshare_core.strategy.universes.definition import UniverseDefinition
from nooshare_core.strategy.universes.membership import MembershipError, MembershipInterval

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
L3 = str(uuid.UUID(int=3))
START, END = date(2015, 1, 1), date(2025, 12, 31)
DEFINITION = UniverseDefinition(
    definition_id="test-universe", version="1", asset_classes=("stock",), exchanges=("sh", "sz")
)


def _dataset(intervals=None, start=START, end=END, **overrides) -> UniverseDataset:
    kwargs: dict = {
        "dataset_id": "uds-test",
        "definition": DEFINITION,
        "start_date": start,
        "end_date": end,
        "intervals": tuple(
            intervals
            if intervals is not None
            else [
                MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
                MembershipInterval(L2, date(2018, 1, 1), None),
            ]
        ),
    }
    kwargs.update(overrides)
    return UniverseDataset(**kwargs)


# --- D-T01 membership queries ----------------------------------------------


def test_d_t01_members_on_returns_the_members_of_that_day():
    dataset = _dataset()
    assert dataset.members_on(date(2016, 6, 1)) == (L1,)
    assert dataset.members_on(date(2019, 6, 1)) == (L1, L2)
    assert dataset.members_on(date(2021, 6, 1)) == (L2,)


def test_d_t05_members_are_returned_in_stable_order():
    dataset = _dataset(
        [
            MembershipInterval(L3, date(2016, 1, 1), None),
            MembershipInterval(L1, date(2016, 1, 1), None),
            MembershipInterval(L2, date(2016, 1, 1), None),
        ]
    )
    assert dataset.members_on(date(2020, 1, 1)) == (L1, L2, L3)
    assert dataset.all_listing_ids == (L1, L2, L3)


def test_d_t04_one_listing_with_two_intervals_is_a_member_of_both():
    dataset = _dataset(
        [
            MembershipInterval(L1, date(2015, 1, 1), date(2018, 1, 1)),
            MembershipInterval(L1, date(2020, 1, 1), date(2022, 1, 1)),
        ]
    )
    assert dataset.contains(L1, date(2017, 6, 1))
    assert not dataset.contains(L1, date(2019, 6, 1))  # 两段之间的空档
    assert dataset.contains(L1, date(2021, 6, 1))
    assert dataset.distinct_listing_count == 1
    assert dataset.member_interval_count == 2


def test_contains_is_false_for_a_listing_that_was_never_a_member():
    assert _dataset().contains(L3, date(2019, 6, 1)) is False


def test_all_listing_ids_is_the_union_not_any_single_day():
    dataset = _dataset()
    assert dataset.all_listing_ids == (L1, L2)
    assert dataset.distinct_listing_count == 2
    # 并集不是某一天的成员集合
    assert dataset.members_on(date(2016, 6, 1)) != dataset.all_listing_ids


# --- D-T02 / D-T03 coverage guards -----------------------------------------


def test_d_t02_querying_before_the_range_is_refused():
    dataset = _dataset()
    with pytest.raises(UniverseCoverageError, match="outside the dataset coverage"):
        dataset.members_on(date(2014, 12, 31))
    with pytest.raises(UniverseCoverageError):
        dataset.contains(L1, date(2014, 12, 31))


def test_d_t03_querying_after_the_range_is_refused():
    dataset = _dataset()
    with pytest.raises(UniverseCoverageError, match="outside the dataset coverage"):
        dataset.members_on(date(2026, 1, 1))


def test_the_range_bounds_themselves_are_queryable():
    dataset = _dataset()
    assert dataset.members_on(START) == (L1,)
    assert dataset.members_on(END) == (L2,)


def test_coverage_contains_is_inclusive_on_both_ends():
    dataset = _dataset()
    assert dataset.coverage_contains(START, END)
    assert dataset.coverage_contains(date(2016, 1, 1), date(2020, 1, 1))
    assert not dataset.coverage_contains(date(2014, 1, 1), END)
    assert not dataset.coverage_contains(START, date(2026, 1, 1))


# --- D-T06 content hash ----------------------------------------------------


def test_d_t06_the_content_hash_is_recomputable_and_ignores_the_id_and_timestamp():
    intervals = [
        MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
        MembershipInterval(L2, date(2018, 1, 1), None),
    ]
    first = _dataset(intervals, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    second = _dataset(
        intervals,
        created_at=datetime(2030, 6, 1, tzinfo=UTC),
        dataset_id="uds-a-different-id",
        source_fingerprints=({"source": "other"},),
    )
    assert first.membership_content_hash() == second.membership_content_hash()
    assert len(first.membership_content_hash()) == 64


def test_the_content_hash_changes_with_any_membership_change():
    base = _dataset().membership_content_hash()
    moved = _dataset(
        [
            MembershipInterval(L1, date(2015, 1, 2), date(2020, 1, 1)),
            MembershipInterval(L2, date(2018, 1, 1), None),
        ]
    ).membership_content_hash()
    shortened = _dataset(
        [
            MembershipInterval(L1, date(2015, 1, 1), date(2019, 1, 1)),
            MembershipInterval(L2, date(2018, 1, 1), None),
        ]
    ).membership_content_hash()
    assert len({base, moved, shortened}) == 3


# --- D-T07 and construction guards -----------------------------------------


def test_d_t07_an_empty_dataset_cannot_be_published():
    with pytest.raises(MembershipError, match="empty UniverseDataset"):
        _dataset([])


def test_input_order_is_normalized_not_rejected():
    """调用方给什么顺序都行，Dataset 自己规范化（重叠仍然拒绝）。"""
    dataset = _dataset(
        [
            MembershipInterval(L2, date(2018, 1, 1), None),
            MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
        ]
    )
    assert [interval.listing_id for interval in dataset.intervals] == [L1, L2]


def test_overlapping_intervals_are_refused_at_construction():
    with pytest.raises(MembershipError, match="overlapping membership intervals"):
        _dataset(
            [
                MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
                MembershipInterval(L1, date(2018, 1, 1), date(2022, 1, 1)),
            ]
        )


def test_intervals_outside_the_declared_range_are_refused():
    with pytest.raises(MembershipError, match="before the dataset range start"):
        _dataset(
            [MembershipInterval(L1, date(2014, 12, 31), None)],
        )
    with pytest.raises(MembershipError, match="after the dataset range end"):
        _dataset([MembershipInterval(L1, date(2015, 1, 1), date(2026, 1, 2))])


def test_an_inverted_range_is_refused():
    with pytest.raises(ValueError, match="after end_date"):
        _dataset(start=END, end=START)


def test_a_missing_dataset_id_is_refused():
    with pytest.raises(ValueError, match="dataset_id is required"):
        _dataset(dataset_id="  ")


def test_only_implemented_temporal_semantics_may_be_claimed():
    assert _dataset().temporal_semantics == TEMPORAL_SEMANTICS_VALID_TIME == "valid_time"
    with pytest.raises(ValueError, match="unsupported temporal_semantics"):
        _dataset(temporal_semantics="bitemporal_pit")


def test_evidence_fields_are_carried_unchanged():
    dataset = _dataset(
        source_fingerprints=({"source_product": "market.listing", "row_count": 5564},),
        strategy_repo_commit_hash="a" * 40,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert dataset.source_fingerprints[0]["row_count"] == 5564
    assert dataset.strategy_repo_commit_hash == "a" * 40
    assert dataset.definition.definition_id == "test-universe"
