"""Public Historical Runtime API: as-of guarantee (no lookahead) + fingerprint."""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.backtest.historical_runtime.api import open_historical_session
from nooshare_core.backtest.historical_runtime.models import SignalAction
from nooshare_core.backtest.historical_runtime.stub_plugin import StubPlugin

LISTING = "000001.SZ"
START = date(2024, 1, 2)
END = date(2024, 1, 8)


def test_session_yields_one_context_per_decision_day(five_day_clock):
    session = open_historical_session(five_day_clock, LISTING, START, END)
    days = [ctx.as_of_date for ctx in session]
    assert days == session.decision_days()
    assert days == [date(2024, 1, d) for d in (2, 3, 4, 5, 8)]


def test_context_never_exposes_future_bars(five_day_clock):
    session = open_historical_session(five_day_clock, LISTING, START, END)
    for ctx in session:
        bars = ctx.get_bars()
        assert bars, "each decision day has a bar in this fixture"
        assert max(b.trade_date for b in bars) <= ctx.as_of_date
        # current bar is exactly the decision day
        assert ctx.get_current_bar().trade_date == ctx.as_of_date


def test_plugin_cannot_see_future_via_session(five_day_clock):
    # A plugin driven purely from the session sees a non-decreasing horizon and
    # never a bar dated after the decision day.
    session = open_historical_session(five_day_clock, LISTING, START, END)
    plugin = StubPlugin(entry_interval=2)
    seen_horizons = []
    for ctx in session:
        sigs = plugin.generate_signals(ctx)
        for s in sigs:
            assert s.signal_date == ctx.as_of_date
            assert s.action == SignalAction.ENTRY
        seen_horizons.append(max(b.trade_date for b in ctx.get_bars()))
    assert seen_horizons == sorted(seen_horizons)


def test_input_fingerprint_is_deterministic_and_scoped(five_day_clock):
    s1 = open_historical_session(five_day_clock, LISTING, START, END)
    s2 = open_historical_session(five_day_clock, LISTING, START, END)
    fp1, fp2 = s1.input_fingerprint(), s2.input_fingerprint()
    assert fp1.content_hash == fp2.content_hash
    assert fp1.row_count == 5
    assert fp1.listing_id == LISTING
    assert fp1.date_range == (START, END)
    # B0: this hand-built clock has no provenance, so the fingerprint is unknown.
    # It used to assert "market.daily_bar" (a caller-default label, not loaded data).
    assert fp1.source_product == "unknown"


def test_fingerprint_changes_when_bars_change(five_day_clock):
    fp = open_historical_session(five_day_clock, LISTING, START, END).input_fingerprint()
    # A different listing series (different content) must hash differently.
    from tests.backtest.historical_runtime.conftest import build_clock

    other = build_clock(
        {
            date(2024, 1, 2): ("10", "11", "9", "10", 1000),
            date(2024, 1, 3): ("10", "11", "9", "99", 1000),  # changed close
            date(2024, 1, 4): ("11", "12", "10", "11.5", 1000),
            date(2024, 1, 5): ("12", "13", "11", "12.5", 1000),
            date(2024, 1, 8): ("12.5", "13", "12", "12.5", 1000),
        }
    )
    fp2 = open_historical_session(other, LISTING, START, END).input_fingerprint()
    assert fp.content_hash != fp2.content_hash


def test_empty_range_fingerprint_raises(five_day_clock):
    session = open_historical_session(
        five_day_clock, LISTING, date(2030, 1, 1), date(2030, 1, 2)
    )
    with pytest.raises(ValueError):
        session.input_fingerprint()



def test_multi_listing_streaming_fingerprint_matches_legacy_json_digest(five_day_clock):
    import hashlib
    import json

    from nooshare_core.backtest.historical_runtime.api import (
        MultiListingSession,
        bar_canonical,
    )
    from nooshare_core.backtest.historical_runtime.universe import Universe

    universe = Universe.of((LISTING,))
    session = MultiListingSession(
        clock=five_day_clock,
        universe=universe,
        start_date=START,
        end_date=END,
    )
    scoped = [
        bar
        for bar in five_day_clock.bar_store.get_bars_as_of(LISTING, END)
        if START <= bar.trade_date <= END
    ]
    legacy_canonical = json.dumps(
        [bar_canonical(bar) for bar in sorted(
            scoped, key=lambda item: (item.listing_id, item.trade_date)
        )],
        sort_keys=True,
        separators=(",", ":"),
    )
    bars_hash = hashlib.sha256(legacy_canonical.encode("utf-8")).hexdigest()
    expected = hashlib.sha256(
        (universe.content_hash() + bars_hash).encode("utf-8")
    ).hexdigest()

    fingerprint = session.input_fingerprint()
    assert fingerprint.row_count == len(scoped) == 5
    assert fingerprint.date_range == (START, END)
    assert fingerprint.content_hash == expected


def test_daily_bar_store_iterator_matches_existing_materialized_order(five_day_clock):
    bars = five_day_clock.bar_store.all_bars()
    assert list(five_day_clock.bar_store.iter_bars()) == bars


def test_multi_listing_fingerprint_excludes_bars_outside_the_session_universe(five_day_clock):
    from nooshare_core.backtest.historical_runtime.api import MultiListingSession
    from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock
    from nooshare_core.backtest.historical_runtime.universe import Universe
    from tests.backtest.builders.trusted_clock_factory import seal_test_clock
    from tests.backtest.historical_runtime.conftest import FIVE_DAY_PRICES, build_clock

    other_clock = build_clock(
        FIVE_DAY_PRICES,
        listing_id="000002.SZ",
        trading_days=list(FIVE_DAY_PRICES),
    )
    combined_clock = seal_test_clock(
        DailyClock(
            calendar=five_day_clock.calendar,
            bar_store=DailyBarStore(
                bars=[
                    *five_day_clock.bar_store.all_bars(),
                    *other_clock.bar_store.all_bars(),
                ]
            ),
            source_product="unknown",
            calendar_source="official",
        )
    )
    session = MultiListingSession(
        clock=combined_clock,
        universe=Universe.of((LISTING,)),
        start_date=START,
        end_date=END,
    )
    expected_session = MultiListingSession(
        clock=five_day_clock,
        universe=Universe.of((LISTING,)),
        start_date=START,
        end_date=END,
    )
    expected = expected_session.input_fingerprint()
    actual = session.input_fingerprint()

    assert actual.row_count == 5
    assert actual.date_range == (START, END)
    assert actual.content_hash == expected.content_hash
