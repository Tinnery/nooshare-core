"""ZScore threshold thesis — feature-input mode, ENTRY only.

The rule is one strict inequality on a published feature value. What is worth
pinning is everything around it: a missing value is not zero, a listing that did
not trade is not a candidate, the thesis never invents an EXIT, and the score it
emits survives the NUMERIC(20,8) round trip that the dataset hash depends on.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.models import Bar, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.infrastructure.feature_reader import FeatureSlice
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.zscore.params import ZScoreParams
from nooshare_core.strategy.theses.zscore.plugin import ZScoreThesis

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
DAY = date(2024, 1, 2)
DAYS = [date(2024, 1, d) for d in (2, 3, 4)]


def _clock(listings: list[str], days: list[date], missing: set[tuple[str, date]] = frozenset()):
    bars = [
        Bar(
            listing_id=listing_id,
            trade_date=day,
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("9"),
            close=Decimal("10"),
            volume=1000,
        )
        for listing_id in listings
        for day in days
        if (listing_id, day) not in missing
    ]
    return DailyClock(
        calendar=TradingCalendar(trading_days=list(days)),
        bar_store=DailyBarStore(bars=bars),
    )


def _single_context(clock: DailyClock, listing_id: str, day: date, values: dict[str, float]):
    return ThesisContext(
        market=clock.get_context_as_of(listing_id, day),
        features=FeatureSlice(
            trade_date=day,
            column="close_zscore",
            values={k: Decimal(str(v)) for k, v in values.items()},
        ),
    )


def _cross_context(clock: DailyClock, listings: list[str], day: date, values: dict[str, float]):
    return ThesisContext(
        market=CrossSectionContext(
            as_of_date=day,
            universe=Universe.of(listings),
            _bar_store=clock.bar_store,
            calendar=clock.calendar,
        ),
        features=FeatureSlice(
            trade_date=day,
            column="close_zscore",
            values={k: Decimal(str(v)) for k, v in values.items()},
        ),
    )


def test_thesis_satisfies_the_backtest_contract():
    assert isinstance(ZScoreThesis("srun"), StrategyPlugin)
    assert ZScoreThesis("srun").plugin_id() == "zscore"


def test_threshold_is_strictly_greater():
    clock = _clock([L1], [DAY])
    thesis = ZScoreThesis("srun", ZScoreParams(entry_threshold=2.0))

    at_threshold = thesis.generate_signals(_single_context(clock, L1, DAY, {L1: 2.0}))
    assert at_threshold == []

    above = thesis.generate_signals(_single_context(clock, L1, DAY, {L1: 2.0000001}))
    assert len(above) == 1 and above[0].action == SignalAction.ENTRY


def test_a_missing_feature_value_emits_nothing():
    clock = _clock([L1], [DAY])
    thesis = ZScoreThesis("srun", ZScoreParams(entry_threshold=2.0))
    assert thesis.generate_signals(_single_context(clock, L1, DAY, {})) == []


def test_it_never_invents_an_exit():
    clock = _clock([L1], DAYS)
    thesis = ZScoreThesis("srun", ZScoreParams(entry_threshold=2.0))
    actions = [
        signal.action
        for day in DAYS
        for signal in thesis.generate_signals(
            _single_context(clock, L1, day, {L1: 5.0 if day != DAYS[1] else 0.1})
        )
    ]
    assert actions == [SignalAction.ENTRY, SignalAction.ENTRY]
    assert SignalAction.EXIT not in actions


def test_a_suspended_listing_is_skipped():
    clock = _clock([L1, L2], DAYS, missing={(L1, DAYS[1])})
    thesis = ZScoreThesis("srun", ZScoreParams(entry_threshold=2.0))
    signals = thesis.generate_signals(
        _cross_context(clock, [L1, L2], DAYS[1], {L1: 9.0, L2: 3.0})
    )
    assert [signal.listing_id for signal in signals] == [L2]


def test_cross_section_emits_in_canonical_order():
    clock = _clock([L1, L2], [DAY])
    thesis = ZScoreThesis("srun", ZScoreParams(entry_threshold=2.0))
    signals = thesis.generate_signals(
        _cross_context(clock, [L2, L1], DAY, {L1: 3.0, L2: 9.0})
    )
    # universe order, not score order: the dataset is sorted later, and the
    # emission order must not depend on which value is larger
    assert [signal.listing_id for signal in signals] == [L1, L2]


def test_signal_identity_score_and_reason():
    clock = _clock([L1], [DAY])
    thesis = ZScoreThesis(
        "srun-z", ZScoreParams(zscore_type="volume", period=5, entry_threshold=1.5)
    )
    signal = thesis.generate_signals(
        ThesisContext(
            market=clock.get_context_as_of(L1, DAY),
            features=FeatureSlice(
                trade_date=DAY,
                column="volume_zscore",
                values={L1: Decimal("3.14159265358979")},
            ),
        )
    )[0]

    assert signal.strategy_run_id == "srun-z"
    assert signal.listing_id == L1
    assert signal.signal_date == DAY
    assert signal.action == SignalAction.ENTRY
    assert signal.reason == "volume_zscore_5>1.5"
    assert signal.score == float(
        Decimal(str(signal.score)).quantize(Decimal("0.00000001"))
    )


def test_asking_for_an_undeclared_feature_column_fails_loudly():
    clock = _clock([L1], [DAY])
    thesis = ZScoreThesis("srun", ZScoreParams(zscore_type="volume"))
    context = _single_context(clock, L1, DAY, {L1: 5.0})  # slice carries close_zscore
    with pytest.raises(KeyError, match="not requested"):
        thesis.generate_signals(context)


@pytest.mark.parametrize(
    "overrides, match",
    [
        ({"period": 1}, "period must be >= 2"),
        ({"entry_threshold": 0}, "entry_threshold must be > 0"),
        ({"zscore_type": "momentum"}, "zscore_type must be"),
    ],
)
def test_invalid_params_are_refused(overrides, match):
    with pytest.raises(ValueError, match=match):
        ZScoreParams(**overrides)


def test_params_declare_one_feature_request():
    params = ZScoreParams(zscore_type="close", period=20)
    request = params.feature_request(Universe.of([L1, L2]), DAYS[0], DAYS[-1])
    assert request.column == "close_zscore"
    assert request.period == 20
    assert request.start_date == DAYS[0] and request.end_date == DAYS[-1]
    assert params.canonical() == {
        "zscore_type": "close",
        "period": 20,
        "entry_threshold": 2.0,
    }
