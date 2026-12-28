"""FirstVolumeThesis unit tests — deterministic, synthetic clock, no DB.

Hand-computed volume paths:
  baseline_days=3, threshold=2.0
  [100,100,100,100,250] -> day5 ratio 250/100 = 2.5, prev ratio 1.0 -> ENTRY
  [100,100,100,250,300] -> day5 ratio 300/150 = 2.0, prev ratio 2.5 -> no
                           re-signal (it is not the *first* crossing)
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.models import Bar, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin

from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.first_volume.params import FirstVolumeParams
from nooshare_core.strategy.theses.first_volume.plugin import (
    FirstVolumeThesis,
    first_volume_crossing,
)

LISTING = "000001.SZ"


def _clock(volumes: list[float | None]) -> DailyClock:
    days = [date(2024, 1, d) for d in range(2, 2 + len(volumes))]
    bars = [
        Bar(
            listing_id=LISTING,
            trade_date=days[i],
            open=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
            volume=volumes[i],
        )
        for i in range(len(volumes))
    ]
    return DailyClock(
        calendar=TradingCalendar(trading_days=days),
        bar_store=DailyBarStore(bars=bars),
    )


def _last_signal(volumes: list[float | None], **kwargs) -> object | None:
    clock = _clock(volumes)
    thesis = FirstVolumeThesis("srun-test", FirstVolumeParams(**kwargs))
    day = clock.calendar.trading_days[-1]
    signals = thesis.generate_signals(
        ThesisContext(market=clock.get_context_as_of(LISTING, day))
    )
    return signals[0] if signals else None


def test_thesis_satisfies_backtest_contract():
    assert isinstance(FirstVolumeThesis("r"), StrategyPlugin)


def test_first_crossing_emits_one_entry_with_the_observed_ratio():
    signal = _last_signal([100, 100, 100, 100, 250], baseline_days=3)
    assert signal is not None
    assert signal.action == SignalAction.ENTRY
    assert signal.score == pytest.approx(2.5)
    assert signal.listing_id == LISTING


def test_second_day_above_threshold_is_not_a_first_crossing():
    assert _last_signal([100, 100, 100, 250, 300], baseline_days=3) is None


def test_unobserved_volume_is_not_zero():
    """A missing volume in the baseline window must not be treated as zero."""
    assert _last_signal([100, None, 100, 100, 250], baseline_days=3) is None


def test_zero_baseline_never_divides_by_zero():
    assert first_volume_crossing([0, 0, 0, 0, 5], 3, 2.0) is None


def test_insufficient_history_emits_nothing():
    assert _last_signal([100, 100, 250], baseline_days=3) is None


def test_threshold_is_exclusive_lower_bound():
    # ratio exactly 2.0 at threshold 2.0 -> signal; at 2.01 -> none
    assert first_volume_crossing([100, 100, 100, 100, 200], 3, 2.0) == pytest.approx(2.0)
    assert first_volume_crossing([100, 100, 100, 100, 200], 3, 2.01) is None


def test_params_reject_a_threshold_that_is_not_a_spurt():
    with pytest.raises(ValueError, match="must be > 1"):
        FirstVolumeParams(volume_ratio_threshold=1.0)
    with pytest.raises(ValueError, match="baseline_days must be >= 1"):
        FirstVolumeParams(baseline_days=0)


def test_score_survives_the_numeric_round_trip():
    """The stored column is NUMERIC(20,8); the hash is recomputed from it."""
    signal = _last_signal([100, 100, 100, 100, 250], baseline_days=3)
    assert signal.score == float(Decimal(str(signal.score)).quantize(Decimal("0.00000001")))
