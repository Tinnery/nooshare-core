"""ThesisContext: market delegation plus a decision-day-only feature slice.

These tests use real Backtest context objects (built from the public
``DailyClock`` / ``DailyBarStore`` classes) rather than mocks, so "delegates
unchanged" is checked against the thing it delegates to.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from nooshare_core.backtest.historical_runtime.clock import (
    AsOfContext,
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.infrastructure.feature_reader import FeatureSlice
from nooshare_core.strategy.theses.context import ListingNotInUniverseError, ThesisContext

LISTING_A = "6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40"
LISTING_B = "6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a41"
DAYS = [date(2024, 1, d) for d in (2, 3, 4, 5, 8)]
CLOSES = {"A": [10, 11, 12, 13, 14], "B": [20, 21, 22, 23, 24]}


def _clock() -> DailyClock:
    bars = [
        Bar(
            listing_id=listing_id,
            trade_date=day,
            open=Decimal(str(close)),
            high=Decimal(str(close + 1)),
            low=Decimal(str(close - 1)),
            close=Decimal(str(close)),
            volume=1000,
        )
        for listing_id, closes in ((LISTING_A, CLOSES["A"]), (LISTING_B, CLOSES["B"]))
        for day, close in zip(DAYS, closes, strict=True)
    ]
    return DailyClock(
        calendar=TradingCalendar(trading_days=DAYS),
        bar_store=DailyBarStore(bars=bars),
        source_product="test.bars",
        calendar_source="official",
    )


def _single(day_index: int = 2) -> AsOfContext:
    return _clock().get_context_as_of(LISTING_A, DAYS[day_index])


def _cross(day_index: int = 2) -> CrossSectionContext:
    return CrossSectionContext(
        as_of_date=DAYS[day_index],
        universe=Universe.of([LISTING_A, LISTING_B]),
        _bar_store=_clock().bar_store,
        calendar=_clock().calendar,
    )


def _slice(day: date, values: dict[str, float] | None = None) -> FeatureSlice:
    return FeatureSlice(
        trade_date=day,
        column="close_zscore",
        values=(
            {LISTING_A: Decimal("2.5"), LISTING_B: Decimal("-0.5")}
            if values is None
            else {k: Decimal(str(v)) for k, v in values.items()}
        ),
    )


# --- market delegation -----------------------------------------------------


def test_wrapper_still_satisfies_the_backtest_decision_context():
    wrapped = ThesisContext(market=_single())
    assert isinstance(wrapped, DecisionContext)


def test_every_market_accessor_delegates_unchanged():
    market = _single()
    wrapped = ThesisContext(market=market)

    assert wrapped.as_of_date == market.as_of_date
    assert wrapped.listing_ids == market.listing_ids == (LISTING_A,)
    assert wrapped.is_tradable(LISTING_A) is market.is_tradable(LISTING_A)
    assert wrapped.tradable_listings() == market.tradable_listings()
    assert wrapped.get_current_bar(LISTING_A) == market.get_current_bar(LISTING_A)
    assert wrapped.get_bars(LISTING_A) == market.get_bars(LISTING_A)
    assert wrapped.get_bars(LISTING_A, 2) == market.get_bars(LISTING_A, 2)
    assert wrapped.get_close_series(LISTING_A) == market.get_close_series(LISTING_A)
    assert wrapped.next_trading_day() == market.next_trading_day()
    assert wrapped.trading_days_since(DAYS[0]) == market.trading_days_since(DAYS[0])


def test_cross_section_wraps_too_and_keeps_both_listings():
    market = _cross()
    wrapped = ThesisContext(market=market, features=_slice(market.as_of_date))

    assert wrapped.listing_ids == (LISTING_A, LISTING_B)
    assert wrapped.tradable_listings() == [LISTING_A, LISTING_B]
    assert wrapped.feature(LISTING_A, "close_zscore") == 2.5
    assert wrapped.feature(LISTING_B, "close_zscore") == -0.5


def test_a_foreign_listing_is_still_refused_through_the_wrapper():
    wrapped = ThesisContext(market=_single())
    with pytest.raises(ValueError):
        wrapped.get_bars(LISTING_B)


def test_a_non_context_market_object_is_refused():
    with pytest.raises(TypeError, match="DecisionContext"):
        ThesisContext(market=object())  # type: ignore[arg-type]


# --- feature access --------------------------------------------------------


def test_feature_returns_the_decision_day_value():
    day = DAYS[2]
    wrapped = ThesisContext(market=_single(2), features=_slice(day))
    assert wrapped.feature_columns() == ("close_zscore",)
    assert wrapped.feature(LISTING_A, "close_zscore") == 2.5


def test_missing_feature_value_is_none_never_zero():
    market = _cross(2)
    wrapped = ThesisContext(
        market=market, features=_slice(DAYS[2], {LISTING_A: 1.5})
    )
    assert wrapped.feature(LISTING_B, "close_zscore") is None


def test_a_run_without_features_cannot_serve_any():
    wrapped = ThesisContext(market=_single(2))
    assert wrapped.feature_columns() == ()
    with pytest.raises(ValueError, match="no feature inputs"):
        wrapped.feature(LISTING_A, "close_zscore")


def test_an_unrequested_column_is_refused():
    wrapped = ThesisContext(market=_single(2), features=_slice(DAYS[2]))
    with pytest.raises(KeyError, match="not requested"):
        wrapped.feature(LISTING_A, "volume_zscore")


def test_a_slice_from_another_day_is_refused_at_construction():
    with pytest.raises(ValueError, match="refusing to mix days"):
        ThesisContext(market=_single(2), features=_slice(DAYS[3]))


def test_features_never_expose_a_later_day():
    # The slice for the decision day holds only that day's values, so a Thesis
    # reading features through the context cannot reach D+1 even though the
    # series the reader loaded covers the whole window.
    wrapped = ThesisContext(market=_single(1), features=_slice(DAYS[1], {LISTING_A: 1.0}))
    assert wrapped.feature(LISTING_A, "close_zscore") == 1.0
    assert wrapped.as_of_date == DAYS[1]


# --- daily Universe membership ---------------------------------------------


def test_daily_membership_narrows_listing_ids_and_tradables():
    wrapped = ThesisContext(
        market=_cross(2), features=_slice(DAYS[2]), eligible_listing_ids=(LISTING_B,)
    )
    assert wrapped.listing_ids == (LISTING_B,)
    assert wrapped.tradable_listings() == [LISTING_B]
    assert wrapped.is_tradable(LISTING_B) is True
    assert wrapped.is_tradable(LISTING_A) is False


def test_a_non_member_is_refused_by_every_listing_accessor():
    wrapped = ThesisContext(
        market=_cross(2), features=_slice(DAYS[2]), eligible_listing_ids=(LISTING_B,)
    )
    with pytest.raises(ListingNotInUniverseError, match="not a member"):
        wrapped.get_current_bar(LISTING_A)
    with pytest.raises(ListingNotInUniverseError, match="not a member"):
        wrapped.get_bars(LISTING_A)
    with pytest.raises(ListingNotInUniverseError, match="not a member"):
        wrapped.get_close_series(LISTING_A)
    with pytest.raises(ListingNotInUniverseError, match="not a member"):
        wrapped.feature(LISTING_A, "close_zscore")


def test_a_suspended_member_is_tradable_false_but_still_a_member():
    # Membership and tradability are different facts: a member with no bar on
    # this day is still in the Universe, it simply cannot trade.
    clock = _clock()
    day = DAYS[3]
    cross = CrossSectionContext(
        as_of_date=day,
        universe=Universe.of([LISTING_A]),
        _bar_store=DailyBarStore(
            bars=[
                bar
                for bar in clock.bar_store.all_bars()
                if not (bar.listing_id == LISTING_A and bar.trade_date == day)
            ]
        ),
        calendar=clock.calendar,
    )
    wrapped = ThesisContext(
        market=cross, eligible_listing_ids=(LISTING_A,)
    )
    assert wrapped.listing_ids == (LISTING_A,)
    assert wrapped.is_tradable(LISTING_A) is False
    assert wrapped.tradable_listings() == []


def test_membership_history_is_not_a_history_filter():
    # LISTING_B is eligible on this day; its earlier bars remain reachable so a
    # rolling window can use data from before it entered the sample.
    wrapped = ThesisContext(
        market=_cross(2), eligible_listing_ids=(LISTING_B,)
    )
    assert [bar.trade_date for bar in wrapped.get_bars(LISTING_B)] == DAYS[:3]
    assert wrapped.get_close_series(LISTING_B) == [
        (DAYS[0], 20.0),
        (DAYS[1], 21.0),
        (DAYS[2], 22.0),
    ]


def test_eligible_ids_must_be_a_known_subset_of_the_market_context():
    with pytest.raises(ValueError, match="does not cover"):
        ThesisContext(market=_cross(2), eligible_listing_ids=("not-a-listing",))


def test_eligible_ids_must_be_deduplicated():
    with pytest.raises(ValueError, match="de-duplicated"):
        ThesisContext(
            market=_cross(2), eligible_listing_ids=(LISTING_A, LISTING_A)
        )


def test_an_empty_membership_is_an_empty_candidate_set_not_an_error():
    wrapped = ThesisContext(market=_cross(2), eligible_listing_ids=())
    assert wrapped.listing_ids == ()
    assert wrapped.tradable_listings() == []
    assert wrapped.is_tradable(LISTING_A) is False
