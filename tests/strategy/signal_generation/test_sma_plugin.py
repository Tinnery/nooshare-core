"""SmaCrossThesis unit tests — deterministic, synthetic clock, no DB.

Price path (short=2, long=3) is hand-designed to produce exactly one golden
cross (ENTRY) and one death cross (EXIT):
    closes = 10, 10, 10, 12, 14, 12, 10
    day4 (Jan5): prev short 10 <= prev long 10, now short 11 > now long 10.67 -> ENTRY
    day7 (Jan8): prev short 13 >= prev long 12.67, now short 11 < now long 12  -> EXIT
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
from nooshare_core.strategy.theses.sma.params import SmaCrossParams
from nooshare_core.strategy.theses.sma.plugin import SmaCrossThesis, detect_sma_cross

LISTING = "000001.SZ"
CLOSES = [10, 10, 10, 12, 14, 12, 10]
DAYS = [date(2024, 1, d) for d in range(2, 9)]  # Jan2..Jan8 (7 decision days)
PARAMS = SmaCrossParams(short_window=2, long_window=3)


def _clock() -> DailyClock:
    bars = [
        Bar(
            listing_id=LISTING,
            trade_date=DAYS[i],
            open=Decimal(str(CLOSES[i])),
            high=Decimal(str(CLOSES[i] + 1)),
            low=Decimal(str(CLOSES[i] - 1)),
            close=Decimal(str(CLOSES[i])),
            volume=1000,
        )
        for i in range(len(DAYS))
    ]
    return DailyClock(
        calendar=TradingCalendar(trading_days=DAYS),
        bar_store=DailyBarStore(bars=bars),
    )


def _context(clock: DailyClock, day: date) -> ThesisContext:
    return ThesisContext(market=clock.get_context_as_of(LISTING, day))


def _run(thesis: SmaCrossThesis, clock: DailyClock) -> dict[date, SignalAction]:
    out: dict[date, SignalAction] = {}
    for day in DAYS:
        for signal in thesis.generate_signals(_context(clock, day)):
            out[day] = signal.action
    return out


def test_thesis_satisfies_backtest_contract():
    assert isinstance(SmaCrossThesis("r"), StrategyPlugin)


def test_sma_cross_entry_then_exit():
    emitted = _run(SmaCrossThesis("srun-test", PARAMS), _clock())
    assert emitted.get(date(2024, 1, 5)) == SignalAction.ENTRY
    assert emitted.get(date(2024, 1, 8)) == SignalAction.EXIT
    assert len(emitted) == 2  # exactly one cross each way, no duplicates


def test_warmup_produces_no_signal():
    emitted = _run(SmaCrossThesis("srun-test", PARAMS), _clock())
    # long_window + 1 = 4 closes needed; the first 3 decision days are warm-up
    for day in (date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)):
        assert day not in emitted


def test_signals_carry_run_identity_and_null_score():
    thesis = SmaCrossThesis("srun-xyz", PARAMS)
    signals = thesis.generate_signals(_context(_clock(), date(2024, 1, 5)))
    assert len(signals) == 1
    signal = signals[0]
    assert signal.strategy_run_id == "srun-xyz"
    assert signal.listing_id == LISTING
    assert signal.signal_date == date(2024, 1, 5)
    assert signal.score is None  # a cross is a fact, not a ranking
    assert signal.action == SignalAction.ENTRY


def test_deterministic_across_instances():
    a = _run(SmaCrossThesis("r", PARAMS), _clock())
    b = _run(SmaCrossThesis("r", PARAMS), _clock())
    assert a == b


def test_invalid_windows_rejected_at_construction():
    with pytest.raises(ValueError):
        SmaCrossParams(short_window=5, long_window=5)
    with pytest.raises(ValueError):
        SmaCrossParams(short_window=6, long_window=3)


def test_only_the_lookback_window_is_read():
    """The cross needs long_window + 1 closes and must not ask for more."""
    assert PARAMS.warmup_bars == 4
    closes = [
        close
        for (_, close) in _context(_clock(), DAYS[-1]).get_close_series(
            LISTING, PARAMS.warmup_bars
        )
    ]
    assert len(closes) == 4
    assert closes == [float(c) for c in CLOSES[-4:]]


def test_the_rule_is_pure_over_the_same_closes():
    closes = [float(c) for c in CLOSES]
    assert detect_sma_cross(closes[:4], 2, 3) == SignalAction.ENTRY
    assert detect_sma_cross(closes[:7], 2, 3) == SignalAction.EXIT
    assert detect_sma_cross(closes[:3], 2, 3) is None  # not enough history
