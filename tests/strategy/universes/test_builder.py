"""Builder：从 Listing Facts 到成员区间（U-T01..U-T12）。

纯领域计算，无数据库、无 Backtest Runtime。每条排除都必须出现在排除清单里并带上
原因——一只证券"没进池子"有五种不同的理由，混在一起就看不出是范围设计还是数据缺口。
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from nooshare_core.strategy.universes.builder import (
    BUILDER_SEMANTICS_VERSION,
    EXCLUDE_ASSET_CLASS,
    EXCLUDE_EXCHANGE,
    EXCLUDE_INVALID_LIFECYCLE,
    EXCLUDE_MISSING_LIST_DATE,
    EXCLUDE_OUTSIDE_RANGE,
    BuildResult,
    ListingFact,
    UniverseBuildError,
    build_membership,
)
from nooshare_core.strategy.universes.catalog import A_SHARE_COMMON_STOCKS
from nooshare_core.strategy.universes.dataset import UniverseDataset
from nooshare_core.strategy.universes.definition import UniverseDefinition

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
L3 = str(uuid.UUID(int=3))
BJ = str(uuid.UUID(int=4))

START, END = date(2015, 1, 1), date(2025, 12, 31)
DEFINITION = UniverseDefinition(
    definition_id="test-universe",
    version="1",
    asset_classes=("stock",),
    exchanges=("sh", "sz"),
)


def _fact(listing_id=L1, asset_class="stock", exchange="sh", list_date=date(2010, 5, 10), delist_date=None):
    return ListingFact(
        listing_id=listing_id,
        asset_class=asset_class,
        exchange=exchange,
        list_date=list_date,
        delist_date=delist_date,
    )


def _build(facts, start=START, end=END, definition=DEFINITION) -> BuildResult:
    return build_membership(definition, facts, start, end)


# --- U-T01 / U-T04 inclusion and clipping ----------------------------------


def test_u_t01_a_listed_stock_is_included_across_the_requested_range():
    result = _build([_fact()])
    assert len(result.intervals) == 1
    interval = result.intervals[0]
    assert interval.listing_id == L1
    # 上市日早于请求起点 -> 裁剪到请求起点
    assert interval.valid_from == START
    assert interval.valid_to_exclusive is None or interval.valid_to_exclusive > END


def test_u_t02_days_before_listing_are_not_members():
    result = _build([_fact(list_date=date(2018, 6, 1))])
    assert result.intervals[0].valid_from == date(2018, 6, 1)
    dataset = _dataset(result)
    assert not dataset.contains(L1, date(2018, 5, 31))
    assert dataset.contains(L1, date(2018, 6, 1))


def test_u_t03_days_after_delisting_are_not_members_but_the_delist_day_is():
    result = _build([_fact(list_date=date(2010, 5, 10), delist_date=date(2022, 8, 15))])
    dataset = _dataset(result)
    assert dataset.contains(L1, date(2022, 8, 15))  # 裁决：退市日含当日
    assert not dataset.contains(L1, date(2022, 8, 16))


def test_u_t04_the_interval_is_clipped_to_the_request():
    result = _build(
        [_fact(list_date=date(2010, 1, 1), delist_date=date(2030, 1, 1))],
        start=date(2015, 1, 1),
        end=date(2025, 12, 31),
    )
    interval = result.intervals[0]
    assert interval.valid_from == date(2015, 1, 1)
    assert interval.valid_to_exclusive == date(2026, 1, 1)  # end 含当日 -> 右开到次日


def test_a_listing_wholly_outside_the_request_is_excluded_with_a_reason():
    result = _build([_fact(list_date=date(2000, 1, 1), delist_date=date(2005, 1, 1))])
    assert result.intervals == ()
    assert [(e.listing_id, e.reason) for e in result.exclusions] == [
        (L1, EXCLUDE_OUTSIDE_RANGE)
    ]


# --- U-T05 / U-T06 scope filters -------------------------------------------


def test_u_t05_a_non_stock_security_is_excluded():
    result = _build([_fact(asset_class="etf"), _fact(listing_id=L2, asset_class="index")])
    assert result.intervals == ()
    assert {e.reason for e in result.exclusions} == {EXCLUDE_ASSET_CLASS}
    assert {e.listing_id for e in result.exclusions} == {L1, L2}


def test_u_t06_an_out_of_scope_exchange_is_excluded():
    result = _build([_fact(exchange="bj", listing_id=BJ), _fact(exchange="sz", listing_id=L2)])
    assert [i.listing_id for i in result.intervals] == [L2]
    assert [(e.listing_id, e.reason) for e in result.exclusions] == [
        (BJ, EXCLUDE_EXCHANGE)
    ]


def test_the_builtin_definition_excludes_bse_end_to_end():
    result = build_membership(
        A_SHARE_COMMON_STOCKS,
        [_fact(listing_id=BJ, exchange="bj"), _fact(listing_id=L2, exchange="sz")],
        START,
        END,
    )
    assert [i.listing_id for i in result.intervals] == [L2]
    assert result.exclusion_counts() == {EXCLUDE_EXCHANGE: 1}


# --- U-T07 / U-T08 / U-T09 bad input ---------------------------------------


def test_u_t07_a_non_uuid_listing_id_is_refused():
    with pytest.raises(UniverseBuildError, match="not a Marketdata Listing UUID"):
        _build([_fact(listing_id="sh600004")])


def test_u_t08_a_missing_list_date_is_reported_never_fabricated():
    result = _build([_fact(list_date=None), _fact(listing_id=L2)])
    assert [i.listing_id for i in result.intervals] == [L2]
    assert [(e.listing_id, e.reason) for e in result.exclusions] == [
        (L1, EXCLUDE_MISSING_LIST_DATE)
    ]
    # 不得用请求起点或其它代理值冒充上市日
    assert all(i.valid_from != START or i.listing_id != L1 for i in result.intervals)


def test_u_t09_duplicate_facts_are_refused_not_overwritten():
    with pytest.raises(UniverseBuildError, match="duplicate ListingFact"):
        _build(
            [
                _fact(list_date=date(2010, 1, 1)),
                _fact(list_date=date(2012, 1, 1)),
            ]
        )


def test_an_inverted_lifecycle_is_excluded_with_its_own_reason():
    result = _build([_fact(list_date=date(2020, 1, 2), delist_date=date(2020, 1, 1))])
    assert result.intervals == ()
    assert result.exclusions[0].reason == EXCLUDE_INVALID_LIFECYCLE


def test_an_inverted_request_range_is_refused():
    with pytest.raises(UniverseBuildError, match="after end_date"):
        _build([_fact()], start=END, end=START)


# --- U-T10 / U-T11 / U-T12 determinism -------------------------------------


def test_u_t10_builder_output_is_already_normalized():
    facts = [
        _fact(listing_id=L2, list_date=date(2016, 1, 1)),
        _fact(listing_id=L1, list_date=date(2010, 1, 1)),
        _fact(listing_id=L3, list_date=date(2018, 1, 1), delist_date=date(2020, 1, 1)),
    ]
    result = _build(facts)
    assert [i.listing_id for i in result.intervals] == [L1, L2, L3]
    # 已规范化 -> 再规范化不改变任何东西（Dataset 构造会强制检查这一点）
    assert _dataset(result).intervals == result.intervals


def test_u_t11_input_order_does_not_change_the_hash():
    facts = [
        _fact(listing_id=L1, list_date=date(2010, 1, 1)),
        _fact(listing_id=L2, list_date=date(2016, 1, 1)),
        _fact(listing_id=L3, list_date=date(2018, 1, 1)),
    ]
    first = _dataset(_build(facts))
    second = _dataset(_build(list(reversed(facts))))
    assert first.membership_content_hash() == second.membership_content_hash()
    assert first.intervals == second.intervals


def test_u_t12_rebuilding_from_the_same_input_is_identical():
    facts = [_fact(listing_id=L1), _fact(listing_id=L2, exchange="sz")]
    a, b = _build(facts), _build(facts)
    assert a.intervals == b.intervals
    assert a.exclusions == b.exclusions
    assert a.builder_semantics_version == b.builder_semantics_version == BUILDER_SEMANTICS_VERSION


def test_a_changed_lifecycle_changes_the_hash():
    # 两个上市日都落在请求范围内，否则裁剪会把差异抹平（裁剪本身另有测试）
    base = _dataset(_build([_fact(listing_id=L1, list_date=date(2016, 1, 1))]))
    other = _dataset(_build([_fact(listing_id=L1, list_date=date(2016, 1, 2))]))
    assert base.membership_content_hash() != other.membership_content_hash()


def test_clipping_can_make_two_lifecycles_indistinguishable():
    """裁剪是有意行为：范围外的差异不进入 Dataset，也就不进入哈希。"""
    a = _build([_fact(listing_id=L1, list_date=date(2010, 1, 1))])
    b = _build([_fact(listing_id=L1, list_date=date(2010, 1, 2))])
    assert a.intervals == b.intervals
    assert a.intervals[0].valid_from == START


# --- reporting -------------------------------------------------------------


def test_every_input_fact_is_either_included_or_excluded():
    facts = [
        _fact(listing_id=L1),
        _fact(listing_id=L2, asset_class="etf"),
        _fact(listing_id=L3, list_date=None),
        _fact(listing_id=BJ, exchange="bj"),
    ]
    result = _build(facts)
    assert result.considered_count == len(facts)
    assert result.exclusion_counts() == {
        EXCLUDE_ASSET_CLASS: 1,
        EXCLUDE_EXCHANGE: 1,
        EXCLUDE_MISSING_LIST_DATE: 1,
    }
    assert [i.listing_id for i in result.intervals] == [L1]


def test_exclusions_are_ordered_deterministically():
    facts = [
        _fact(listing_id=L3, asset_class="etf"),
        _fact(listing_id=L1, asset_class="bond"),
        _fact(listing_id=L2, exchange="bj"),
    ]
    result = _build(facts)
    assert [(e.reason, e.listing_id) for e in result.exclusions] == [
        (EXCLUDE_ASSET_CLASS, L1),
        (EXCLUDE_ASSET_CLASS, L3),
        (EXCLUDE_EXCHANGE, L2),
    ]


def _dataset(result: BuildResult) -> UniverseDataset:
    return UniverseDataset(
        dataset_id="uds-test",
        definition=DEFINITION,
        start_date=result.requested_start,
        end_date=result.requested_end,
        intervals=result.intervals,
    )
