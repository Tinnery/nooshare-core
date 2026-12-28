"""P1 CrossSectionContext — multi-listing as-of context for one decision day.

The multi-security generalization of P0's single-listing AsOfContext. For a given
decision day it exposes, per universe listing, only the bars up to and including
that day (strict as-of). A listing that has no bar on the decision day is NOT
tradable that day (suspended / not-yet-listed / delisted / missing) — it is
reported as such and never fabricated as a normal trading day (P1 acceptance:
"不将停牌、缺失数据伪装成正常交易日").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from nooshare_core.backtest.historical_runtime.clock import (
    AsOfContext,
    DailyBarStore,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe


@dataclass(frozen=True)
class CrossSectionContext:
    as_of_date: date
    universe: Universe
    _bar_store: DailyBarStore = field(repr=False)
    calendar: TradingCalendar

    @property
    def listing_ids(self) -> tuple[str, ...]:
        """Universe membership in canonical (sorted, de-duplicated) order."""
        return self.universe.listing_ids

    def for_listing(self, listing_id: str) -> AsOfContext:
        """A single-listing view of this decision day (still strictly as-of).

        Returns the same AsOfContext shape a single-listing session yields, so
        one Thesis implementation can serve both the single-listing and the
        cross-sectional mode. The view is scoped to ``listing_id``: it refuses
        to expose any other listing, and it fabricates nothing — a listing with
        no bar today simply reports as untradable.
        """
        if listing_id not in self.universe.listing_ids:
            raise ValueError(
                f"listing {listing_id!r} is not in universe {self.universe.tag()}"
            )
        return AsOfContext(
            listing_id=listing_id,
            as_of_date=self.as_of_date,
            _bar_store=self._bar_store,
            calendar=self.calendar,
        )

    def is_tradable(self, listing_id: str) -> bool:
        """A listing is tradable on the decision day iff it has a bar that day."""
        return self._bar_store.get_bar(listing_id, self.as_of_date) is not None

    def tradable_listings(self) -> list[str]:
        """Universe listings that actually traded on the decision day (stable order)."""
        return [lid for lid in self.universe.listing_ids if self.is_tradable(lid)]

    def get_current_bar(self, listing_id: str) -> Bar | None:
        return self._bar_store.get_bar(listing_id, self.as_of_date)

    def get_bars(self, listing_id: str, lookback: int | None = None) -> list[Bar]:
        return self._bar_store.get_bars_as_of(listing_id, self.as_of_date, lookback)

    def get_close_series(
        self, listing_id: str, lookback: int | None = None
    ) -> list[tuple[date, float]]:
        return self._bar_store.get_close_series_as_of(listing_id, self.as_of_date, lookback)

    def next_trading_day(self) -> date | None:
        return self.calendar.next_day(self.as_of_date)

    def trading_days_since(self, day: date) -> int:
        """Trading days in ``(day, as_of_date]`` — the calendar-based interval.

        Cooldown and holding-period rules must count trading days, not bars: a
        suspended listing produces no bar but the market day still elapsed.
        """
        return self.calendar.days_between_count(day, self.as_of_date)
