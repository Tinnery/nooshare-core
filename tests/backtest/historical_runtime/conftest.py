"""P0 test fixtures: deterministic clocks and bar series (no DB, no network)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.models import Bar
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

TEST_LISTING = "000001.SZ"

# Five consecutive trading days. Prices chosen so the reference scenario is
# hand-computable: ENTRY decided 01-02 fills at 01-03 open=10; EXIT decided
# 01-04 fills at 01-05 open=12.
FIVE_DAY_PRICES: dict[date, tuple] = {
    date(2024, 1, 2): ("10", "11", "9", "10", 1000),
    date(2024, 1, 3): ("10", "11", "9", "10.5", 1000),
    date(2024, 1, 4): ("11", "12", "10", "11.5", 1000),
    date(2024, 1, 5): ("12", "13", "11", "12.5", 1000),
    date(2024, 1, 8): ("12.5", "13", "12", "12.5", 1000),
}


def build_clock(
    prices: dict[date, tuple],
    listing_id: str = TEST_LISTING,
    trading_days: list[date] | None = None,
) -> DailyClock:
    """Bar-derived calendars are labeled bars; explicit day sets may be official."""
    days = sorted(prices) if trading_days is None else sorted(trading_days)
    calendar_source = "bars" if trading_days is None else "official"
    calendar = TradingCalendar(trading_days=days)
    bars = [
        Bar(
            listing_id=listing_id,
            trade_date=d,
            open=Decimal(str(ohlc[0])),
            high=Decimal(str(ohlc[1])),
            low=Decimal(str(ohlc[2])),
            close=Decimal(str(ohlc[3])),
            volume=int(ohlc[4]),
        )
        for d, ohlc in prices.items()
    ]
    return seal_test_clock(
        DailyClock(
            calendar=calendar,
            bar_store=DailyBarStore(bars=bars),
            source_product="unknown",
            calendar_source=calendar_source,
        )
    )


@pytest.fixture
def five_day_clock() -> DailyClock:
    return build_clock(FIVE_DAY_PRICES, trading_days=list(FIVE_DAY_PRICES))


@pytest.fixture
def listing_id() -> str:
    return TEST_LISTING
