"""Fixed Raw + HFQ dual-series fixture for the B0 price/calendar semantics contract.

HFQ prices are deliberately 2x Raw so any price-convention mix is detectable.
Jan 04 is an official trading day with no bar in either series (a halt).
B1: fixture clocks carry real ``test_fixture`` seals rather than hand-assigned
source labels.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ, SOURCE_RAW
from nooshare_core.backtest.historical_runtime.models import Bar
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

B0_LISTING = "000001.SZ"
B0_START = date(2024, 1, 2)
B0_END = date(2024, 1, 8)
B0_HALT_DAY = date(2024, 1, 4)
B0_OFFICIAL_DAYS = (
    B0_START,
    date(2024, 1, 3),
    B0_HALT_DAY,
    date(2024, 1, 5),
    B0_END,
)

# Raw OHLCV. Jan 03 open is 11; Jan 05 open is 13; Jan 08 close is 14.
_RAW_OHLCV: dict[date, tuple[str, str, str, str, int]] = {
    B0_START: ("10", "11", "9", "10", 1000),
    date(2024, 1, 3): ("11", "12", "10", "11", 1000),
    date(2024, 1, 5): ("13", "14", "12", "13", 1000),
    B0_END: ("14", "15", "13", "14", 1000),
}
_HFQ_FACTOR = Decimal("2")


def _bars(prices: dict[date, tuple[str, str, str, str, int]], listing_id: str) -> tuple[Bar, ...]:
    """Materialize the fixed price map into immutable Bars, ordered by date."""
    result: list[Bar] = []
    for trade_date in sorted(prices):
        o, h, low, c, volume = prices[trade_date]
        result.append(
            Bar(
                listing_id=listing_id,
                trade_date=trade_date,
                open=Decimal(o),
                high=Decimal(h),
                low=Decimal(low),
                close=Decimal(c),
                volume=volume,
            )
        )
    return tuple(result)


def _hfq_prices() -> dict[date, tuple[str, str, str, str, int]]:
    """Scale every Raw field by the fixed factor; volume keeps raw semantics."""
    scaled: dict[date, tuple[str, str, str, str, int]] = {}
    for trade_date, (o, h, low, c, volume) in _RAW_OHLCV.items():
        scaled[trade_date] = (
            str(Decimal(o) * _HFQ_FACTOR),
            str(Decimal(h) * _HFQ_FACTOR),
            str(Decimal(low) * _HFQ_FACTOR),
            str(Decimal(c) * _HFQ_FACTOR),
            volume,
        )
    return scaled


@dataclass(frozen=True)
class DualSeriesFixture:
    """One listing, two deliberately distinct price series and one official calendar."""

    listing_id: str
    calendar: TradingCalendar
    raw_bars: tuple[Bar, ...]
    hfq_bars: tuple[Bar, ...]
    halt_day: date

    def clock_for(
        self,
        bars: tuple[Bar, ...],
        source_product: str,
        *,
        calendar: TradingCalendar | None = None,
        calendar_source: str = "official",
    ) -> DailyClock:
        """Build a clock carrying a real sealed provenance, as the loader does."""
        clock = DailyClock(
            calendar=calendar if calendar is not None else self.calendar,
            bar_store=DailyBarStore(list(bars)),
            source_product=source_product,
            calendar_source=calendar_source,
        )
        return seal_test_clock(
            clock, source_product=source_product, calendar_source=calendar_source
        )

    def research_clock(self) -> DailyClock:
        """HFQ research input: signals and as-of context read this clock."""
        return self.clock_for(self.hfq_bars, SOURCE_HFQ)

    def execution_clock(self) -> DailyClock:
        """Raw execution/mark input: fills and final equity read this clock."""
        return self.clock_for(self.raw_bars, SOURCE_RAW)


def build_dual_series_fixture() -> DualSeriesFixture:
    """Construct the fixed Raw + HFQ pair used by all B0 acceptance tests."""
    calendar = TradingCalendar(list(B0_OFFICIAL_DAYS))
    return DualSeriesFixture(
        listing_id=B0_LISTING,
        calendar=calendar,
        raw_bars=_bars(_RAW_OHLCV, B0_LISTING),
        hfq_bars=_bars(_hfq_prices(), B0_LISTING),
        halt_day=B0_HALT_DAY,
    )
