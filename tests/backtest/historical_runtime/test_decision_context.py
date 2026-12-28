"""Generic DecisionContext contract: one shape for single-listing and cross-section.

Contract v2 generalised ``generate_signals`` from ``AsOfContext`` to
``DecisionContext`` so one Thesis implementation can serve both the
single-listing and the cross-sectional mode. These tests pin the properties that
make that safe:

  * both concrete contexts satisfy the Protocol;
  * ``CrossSectionContext.for_listing()`` narrows to one listing and refuses to
    leak any other listing's bars;
  * trading-day counting is calendar based, so a suspension does not shorten a
    cooldown;
  * the same decision rule driven through either context yields the same answer
    for the same listing and day.
"""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.backtest.historical_runtime.api import (
    open_historical_session,
    open_multi_session,
)
from nooshare_core.backtest.historical_runtime.clock import AsOfContext
from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.portfolio.conftest import A_SERIES, B_SERIES, DAYS, build_multi_clock

LISTING = "000001.SZ"
START = date(2024, 1, 2)
END = date(2024, 1, 10)


def _ab_clock(b_series: dict | None = None):
    return build_multi_clock(
        {"A": A_SERIES, "B": B_SERIES if b_series is None else b_series},
        calendar=DAYS,
    )


def _cross_section(clock, day: date):
    session = open_multi_session(clock, Universe.of(["A", "B"]), DAYS[0], DAYS[-1])
    return next(ctx for ctx in session if ctx.as_of_date == day)


def test_as_of_context_satisfies_decision_context(five_day_clock):
    session = open_historical_session(five_day_clock, LISTING, START, END)
    ctx = next(iter(session))
    assert isinstance(ctx, DecisionContext)
    assert isinstance(ctx, AsOfContext)
    assert ctx.listing_ids == (LISTING,)
    assert ctx.tradable_listings() == [LISTING]


def test_cross_section_satisfies_decision_context():
    ctx = _cross_section(_ab_clock(), DAYS[3])
    assert isinstance(ctx, DecisionContext)
    assert ctx.listing_ids == ("A", "B")
    assert ctx.tradable_listings() == ["A", "B"]


def test_for_listing_narrows_to_one_listing_without_leaking_others():
    cross = _cross_section(_ab_clock(), DAYS[3])
    view = cross.for_listing("A")

    assert isinstance(view, AsOfContext)
    assert isinstance(view, DecisionContext)
    assert view.listing_ids == ("A",)
    assert view.as_of_date == cross.as_of_date
    # Same facts, same as-of truncation, no duplicated store.
    assert [b.trade_date for b in view.get_bars()] == [
        b.trade_date for b in cross.get_bars("A")
    ]
    assert view.get_close_series() == cross.get_close_series("A")

    # The view is scoped: asking it for another listing is an error, not a
    # silent switch of subject.
    with pytest.raises(ValueError):
        view.get_bars("B")
    with pytest.raises(ValueError):
        view.get_current_bar("B")
    with pytest.raises(ValueError):
        view.is_tradable("B")


def test_single_listing_context_refuses_foreign_listing(five_day_clock):
    ctx = next(iter(open_historical_session(five_day_clock, LISTING, START, END)))
    with pytest.raises(ValueError):
        ctx.get_bars("SOME-OTHER-LISTING")


def test_for_listing_rejects_non_member():
    cross = _cross_section(_ab_clock(), DAYS[3])
    with pytest.raises(ValueError):
        cross.for_listing("ZZZ")


def test_trading_days_count_is_calendar_based_across_a_suspension():
    # B is halted on DAYS[2] (Jan4): no bar, but the market day still elapsed.
    suspended = {day: ohlc for day, ohlc in B_SERIES.items() if day != DAYS[2]}
    clock = _ab_clock(suspended)

    halted = _cross_section(clock, DAYS[2])
    assert not halted.is_tradable("B")
    assert halted.tradable_listings() == ["A"]

    later = _cross_section(clock, DAYS[4])  # Jan8
    # (Jan3, Jan8] = Jan4, Jan5, Jan8 -> 3 trading days for both listings.
    assert later.trading_days_since(DAYS[1]) == 3
    assert later.for_listing("B").trading_days_since(DAYS[1]) == 3

    # A cooldown counted in BARS would see only 2 days for the halted listing
    # and release it one trading day early; the calendar count does not.
    bars_b = [b for b in later.for_listing("B").get_bars() if b.trade_date > DAYS[1]]
    bars_a = [b for b in later.for_listing("A").get_bars() if b.trade_date > DAYS[1]]
    assert len(bars_b) == 2
    assert len(bars_a) == 3


def test_same_rule_same_answer_in_both_modes():
    def last_close(ctx, listing_id: str) -> float | None:
        bar = ctx.get_current_bar(listing_id)
        return None if bar is None else float(bar.close)

    clock = _ab_clock()
    day = DAYS[3]
    cross = _cross_section(clock, day)
    single = next(
        ctx
        for ctx in open_historical_session(clock, "A", DAYS[0], DAYS[-1])
        if ctx.as_of_date == day
    )

    assert last_close(single, "A") == last_close(cross, "A")
    assert last_close(single, "A") == last_close(cross.for_listing("A"), "A")
    assert single.tradable_listings() == cross.for_listing("A").tradable_listings()
    assert single.next_trading_day() == cross.next_trading_day()
