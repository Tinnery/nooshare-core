"""P1 Universe + CrossSectionContext tests (multi-listing, no DB)."""

from __future__ import annotations

import pytest

from nooshare_core.backtest.historical_runtime.api import open_multi_session
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.portfolio.conftest import A_SERIES, DAYS, build_multi_clock


def test_universe_dedup_sort_hash():
    u1 = Universe.of(["B", "A", "A"])
    assert u1.listing_ids == ("A", "B")
    assert len(u1) == 2
    assert "A" in u1 and "C" not in u1
    assert u1.content_hash() == Universe.of(["A", "B"]).content_hash()
    assert u1.tag() == Universe.of(["A", "B"]).tag()


def test_universe_empty_raises():
    with pytest.raises(ValueError):
        Universe.of([])


def test_universe_hash_changes_with_membership():
    assert Universe.of(["A", "B"]).content_hash() != Universe.of(["A", "C"]).content_hash()


def test_cross_section_tradable_and_no_future(two_listing_clock, universe_ab):
    session = open_multi_session(two_listing_clock, universe_ab, DAYS[0], DAYS[6])
    ctxs = list(session)
    assert len(ctxs) == 7
    ctx = ctxs[3]  # Jan5
    assert ctx.as_of_date == DAYS[3]
    assert ctx.tradable_listings() == ["A", "B"]
    assert ctx.is_tradable("A") and ctx.is_tradable("B")
    for lid in ("A", "B"):
        assert max(b.trade_date for b in ctx.get_bars(lid)) <= DAYS[3]
        assert ctx.get_current_bar(lid).trade_date == DAYS[3]


def test_cross_section_suspension_not_tradable():
    # C trades Jan2 then is suspended (no bar) for the rest of the window.
    clock = build_multi_clock({"A": A_SERIES, "C": {DAYS[0]: (10, 10)}}, calendar=DAYS)
    session = open_multi_session(clock, Universe.of(["A", "C"]), DAYS[0], DAYS[6])
    by_day = {c.as_of_date: c for c in session}
    assert by_day[DAYS[0]].tradable_listings() == ["A", "C"]
    assert by_day[DAYS[1]].tradable_listings() == ["A"]  # C halted Jan3
    assert not by_day[DAYS[1]].is_tradable("C")


def test_universe_input_fingerprint_deterministic(two_listing_clock, universe_ab):
    fp1 = open_multi_session(two_listing_clock, universe_ab, DAYS[0], DAYS[6]).input_fingerprint()
    fp2 = open_multi_session(two_listing_clock, universe_ab, DAYS[0], DAYS[6]).input_fingerprint()
    assert fp1.content_hash == fp2.content_hash
    assert fp1.row_count == 14  # 7 days x 2 listings
    assert fp1.listing_id.startswith("universe[2]:")
