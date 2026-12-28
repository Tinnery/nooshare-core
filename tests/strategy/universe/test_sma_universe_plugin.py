"""SmaCrossThesis in cross-section mode — multi-listing, synthetic clock, no DB.

The same thesis serves one listing and a Universe: it walks
``tradable_listings()`` and applies the identical pure rule per listing. Both
listings share the close path 10,10,10,12,14,12,10 (short=2/long=3), so each
golden-crosses on Jan5 (ENTRY) and death-crosses on Jan8 (EXIT). A third listing
'C' is suspended on Jan5 (no bar) and must be skipped, never fabricated.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.api import open_multi_session
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.models import Bar, SignalAction
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.sma.params import SmaCrossParams
from nooshare_core.strategy.theses.sma.plugin import SmaCrossThesis

DAYS = [date(2024, 1, d) for d in (2, 3, 4, 5, 6, 7, 8)]
CLOSES = [10, 10, 10, 12, 14, 12, 10]
PARAMS = SmaCrossParams(short_window=2, long_window=3)


def _bar(listing_id: str, day: date, close: int) -> Bar:
    return Bar(
        listing_id,
        day,
        Decimal(str(close)),
        Decimal(str(close + 1)),
        Decimal(str(close - 1)),
        Decimal(str(close)),
        1000,
    )


def _clock(series: dict[str, list[date]]) -> DailyClock:
    bars = [
        _bar(listing_id, day, CLOSES[index])
        for listing_id, days in series.items()
        for index, day in enumerate(days)
    ]
    return DailyClock(TradingCalendar(list(DAYS)), DailyBarStore(bars=bars))


def _collect(thesis: SmaCrossThesis, clock: DailyClock, universe: Universe):
    by_day: dict[date, list] = {}
    for context in open_multi_session(clock, universe, DAYS[0], DAYS[-1]):
        signals = thesis.generate_signals(ThesisContext(market=context))
        if signals:
            by_day[context.as_of_date] = list(signals)
    return by_day


def test_cross_section_emits_per_listing():
    clock = _clock({"A": DAYS, "B": DAYS})
    by_day = _collect(SmaCrossThesis("srun", PARAMS), clock, Universe.of(["A", "B"]))
    assert len(by_day[DAYS[3]]) == 2  # Jan5: ENTRY for A and B
    assert all(s.action == SignalAction.ENTRY for s in by_day[DAYS[3]])
    assert {s.listing_id for s in by_day[DAYS[3]]} == {"A", "B"}
    assert all(s.signal_date == DAYS[3] for s in by_day[DAYS[3]])
    assert len(by_day[DAYS[6]]) == 2  # Jan8: EXIT for A and B
    assert all(s.action == SignalAction.EXIT for s in by_day[DAYS[6]])


def test_cross_section_skips_suspended_listing():
    # C only has bars Jan2..Jan4 -> suspended on the Jan5 cross day -> skipped.
    clock = _clock({"A": DAYS, "B": DAYS, "C": DAYS[:3]})
    universe = Universe.of(["A", "B", "C"])
    by_day = _collect(SmaCrossThesis("srun", PARAMS), clock, universe)
    jan5 = by_day[DAYS[3]]
    assert {s.listing_id for s in jan5} == {"A", "B"}  # C not tradable on Jan5
    assert all(s.score is None for s in jan5)


def test_cross_section_order_is_canonical():
    clock = _clock({"A": DAYS, "B": DAYS})
    universe = Universe.of(["B", "A"])  # of() sorts -> A, B
    first = _collect(SmaCrossThesis("srun", PARAMS), clock, universe)[DAYS[3]]
    second = _collect(SmaCrossThesis("srun", PARAMS), clock, universe)[DAYS[3]]
    assert [s.listing_id for s in first] == [s.listing_id for s in second] == ["A", "B"]


def test_single_and_multi_mode_agree_for_one_listing():
    """One listing through a cross-section == the same listing alone."""
    from nooshare_core.backtest.historical_runtime.api import open_historical_session

    clock = _clock({"A": DAYS})

    multi = _collect(SmaCrossThesis("srun", PARAMS), clock, Universe.of(["A"]))
    multi_view = {day: [(s.action, s.listing_id) for s in sigs] for day, sigs in multi.items()}

    thesis = SmaCrossThesis("srun", PARAMS)
    single_view: dict[date, list] = {}
    for context in open_historical_session(clock, "A", DAYS[0], DAYS[-1]):
        signals = thesis.generate_signals(ThesisContext(market=context))
        if signals:
            single_view[context.as_of_date] = [
                (s.action, s.listing_id) for s in signals
            ]

    assert multi_view == single_view
