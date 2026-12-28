"""P1 fixtures: deterministic multi-listing clocks (no DB).

Scenario (short=2/long=3 not needed here — signals are explicit):
  A: ENTRY decided Jan2 -> fills Jan3 open=10 ; EXIT decided Jan4 -> fills Jan5 open=12
  B: ENTRY decided Jan3 -> fills Jan4 open=20 ; held to Jan10 close=22
Hand-computable result with initial_cash=100000, fixed 100 shares:
  final_cash = 100000 - 1000 + 1200 - 2000 = 98200
  final_equity = 98200 + 100*22 = 100400  (A flat, B holds 100)
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

DAYS = [date(2024, 1, d) for d in (2, 3, 4, 5, 8, 9, 10)]

A_SERIES = {
    DAYS[0]: (10, 10), DAYS[1]: (10, 10.5), DAYS[2]: (11, 11.5), DAYS[3]: (12, 12.5),
    DAYS[4]: (12.5, 12.5), DAYS[5]: (12.5, 12.5), DAYS[6]: (12.5, 12.5),
}
B_SERIES = {
    DAYS[0]: (20, 20), DAYS[1]: (20, 20.5), DAYS[2]: (20, 21), DAYS[3]: (21, 21.5),
    DAYS[4]: (21.5, 22), DAYS[5]: (22, 22), DAYS[6]: (22, 22),
}


def make_bar(lid: str, d: date, o: float, c: float, v: int = 1000) -> Bar:
    return Bar(
        listing_id=lid,
        trade_date=d,
        open=Decimal(str(o)),
        high=Decimal(str(max(o, c) + 1)),
        low=Decimal(str(min(o, c) - 1)),
        close=Decimal(str(c)),
        volume=v,
    )


def build_multi_clock(series: dict[str, dict], calendar: list[date] | None = None) -> DailyClock:
    cal = TradingCalendar(list(calendar or DAYS))
    bars = [
        make_bar(lid, d, o, c)
        for lid, daymap in series.items()
        for d, (o, c) in daymap.items()
    ]
    return seal_test_clock(
        DailyClock(
            calendar=cal,
            bar_store=DailyBarStore(bars=bars),
            source_product="unknown",
            calendar_source="official",
        )
    )


@pytest.fixture
def two_listing_clock() -> DailyClock:
    return build_multi_clock({"A": A_SERIES, "B": B_SERIES})


@pytest.fixture
def universe_ab() -> Universe:
    return Universe.of(["A", "B"])
