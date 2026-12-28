"""Generic read-only decision context — the shape the Plugin Contract speaks.

Backtest owns the historical clock and builds the as-of contexts; Strategy owns
what it does with them. This module fixes the *shape* both sides agree on
without binding the Plugin Contract to one concrete class:

  * ``clock.AsOfContext`` (one listing) and ``cross_section.CrossSectionContext``
    (a whole Universe on one decision day) both satisfy it, so a single Thesis
    implementation serves the single-listing and the cross-sectional mode;
  * ``CrossSectionContext.for_listing()`` narrows a cross-section back to the
    single-listing shape without duplicating the bar store;
  * a Strategy-side wrapper (``nooshare_core.strategy.theses.context.ThesisContext``)
    can layer a decision-day feature slice on top and still be handed to
    ``generate_signals``.

Read-only by contract. Nothing here exposes a database handle, a loader, or any
value dated after ``as_of_date``: a context is a view over already-loaded,
already-sealed facts, never a data source.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from nooshare_core.backtest.historical_runtime.models import Bar


@runtime_checkable
class DecisionContext(Protocol):
    """The read-only market view handed to a Plugin on one decision day.

    Every accessor is as-of ``as_of_date``, inclusive. A listing without a bar
    on that day is untradable: it is reported as such, never filled in from a
    later bar, and never silently dropped from ``listing_ids``.
    """

    @property
    def as_of_date(self) -> date:
        """The decision day. Nothing dated after it is observable."""
        ...

    @property
    def listing_ids(self) -> tuple[str, ...]:
        """Listings this context covers, in canonical stable order."""
        ...

    def is_tradable(self, listing_id: str) -> bool:
        """True iff the listing actually has a bar on the decision day."""
        ...

    def tradable_listings(self) -> list[str]:
        """The subset of ``listing_ids`` that traded, in stable order."""
        ...

    def get_current_bar(self, listing_id: str) -> Bar | None:
        """The decision day's bar, or None when the listing did not trade."""
        ...

    def get_bars(self, listing_id: str, lookback: int | None = None) -> list[Bar]:
        """Bars up to and including the decision day, oldest first."""
        ...

    def get_close_series(
        self, listing_id: str, lookback: int | None = None
    ) -> list[tuple[date, float]]:
        """``(trade_date, close)`` pairs up to and including the decision day."""
        ...

    def next_trading_day(self) -> date | None:
        """The next trading day after the decision day, if the calendar knows it."""
        ...

    def trading_days_since(self, day: date) -> int:
        """Trading days in ``(day, as_of_date]`` — calendar counting, not bars.

        Cooldown and holding-period rules must use this: a suspended listing
        produces no bar, but the market day still elapsed.
        """
        ...


__all__ = ["DecisionContext"]
