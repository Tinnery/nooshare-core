"""Session warmup: the driven range widens, the output range does not.

A Strategy run needs history before its first published signal (moving-average
warm-up, stateful cooldowns). Warmup must be explicit, must not leak future
data, and must appear in the input fingerprint: bars that were delivered but
never fingerprinted cannot later be claimed as run evidence.

Fixture calendar (``five_day_clock``): Jan 2, 3, 4, 5, 8 of 2024.
"""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.backtest.historical_runtime.api import (
    open_historical_session,
    open_multi_session,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.portfolio.conftest import A_SERIES, B_SERIES, DAYS, build_multi_clock

LISTING = "000001.SZ"
JAN2, JAN4, JAN8 = date(2024, 1, 2), date(2024, 1, 4), date(2024, 1, 8)


def test_warmup_widens_the_drive_but_not_the_output(five_day_clock):
    session = open_historical_session(
        five_day_clock, LISTING, JAN4, JAN8, warmup_days=2
    )

    assert session.output_start_date == JAN4
    assert session.warmup_start_date == JAN2
    assert [ctx.as_of_date for ctx in session] == [
        date(2024, 1, d) for d in (2, 3, 4, 5, 8)
    ]
    assert session.decision_days() == [date(2024, 1, d) for d in (2, 3, 4, 5, 8)]
    assert session.output_days() == [date(2024, 1, d) for d in (4, 5, 8)]
    assert session.trading_days_between(session.warmup_start_date, JAN4) == 2


def test_warmup_fingerprint_covers_the_bars_it_delivered(five_day_clock):
    warmed = open_historical_session(
        five_day_clock, LISTING, JAN4, JAN8, warmup_days=2
    ).input_fingerprint()
    plain = open_historical_session(five_day_clock, LISTING, JAN4, JAN8).input_fingerprint()
    explicit = open_historical_session(
        five_day_clock, LISTING, JAN2, JAN8
    ).input_fingerprint()

    assert plain.row_count == 3
    assert plain.date_range == (JAN4, JAN8)
    # Warmup bars were delivered, so they are part of the input evidence.
    assert warmed.row_count == 5
    assert warmed.date_range == (JAN2, JAN8)
    # Widening by warmup is indistinguishable from starting earlier on purpose.
    assert warmed.content_hash == explicit.content_hash
    assert warmed.content_hash != plain.content_hash


def test_warmup_clamps_and_the_shortfall_is_visible(five_day_clock):
    session = open_historical_session(
        five_day_clock, LISTING, JAN4, JAN8, warmup_days=10
    )

    assert session.warmup_start_date == JAN2  # earliest day the calendar knows
    achieved = session.trading_days_between(session.warmup_start_date, JAN4)
    assert achieved == 2
    assert achieved < session.warmup_days  # a caller can detect the shortfall


def test_warmup_never_exposes_the_future(five_day_clock):
    session = open_historical_session(
        five_day_clock, LISTING, JAN4, JAN8, warmup_days=2
    )
    for ctx in session:
        bars = ctx.get_bars()
        assert bars
        assert max(bar.trade_date for bar in bars) <= ctx.as_of_date
        assert ctx.get_current_bar().trade_date == ctx.as_of_date


def test_negative_warmup_is_rejected(five_day_clock):
    with pytest.raises(ValueError):
        open_historical_session(five_day_clock, LISTING, JAN4, JAN8, warmup_days=-1)


def test_multi_session_warmup_widens_drive_and_fingerprint():
    clock = build_multi_clock({"A": A_SERIES, "B": B_SERIES}, calendar=DAYS)
    universe = Universe.of(["A", "B"])
    start, end = DAYS[2], DAYS[-1]  # Jan4 .. Jan10

    session = open_multi_session(clock, universe, start, end, warmup_days=2)
    assert session.warmup_start_date == DAYS[0]
    assert session.output_start_date == start
    assert session.decision_days() == DAYS
    assert session.output_days() == DAYS[2:]
    assert session.trading_days_between(session.warmup_start_date, start) == 2

    warmed = session.input_fingerprint()
    plain = open_multi_session(clock, universe, start, end).input_fingerprint()
    assert plain.row_count == 10  # 5 output days x 2 listings
    assert warmed.row_count == 14  # 7 driven days x 2 listings
    assert warmed.date_range == (DAYS[0], DAYS[-1])

    # Every context in the widened drive is still strictly as-of.
    for ctx in session:
        for listing_id in ctx.tradable_listings():
            assert max(b.trade_date for b in ctx.get_bars(listing_id)) <= ctx.as_of_date
