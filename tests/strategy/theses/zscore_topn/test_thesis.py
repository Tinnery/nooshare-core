"""ZScore Top-N Cooldown thesis — selection, ranking and cooldown semantics.

Driven over a synthetic clock and hand-written feature slices (no DB): the point
is the decision rule, and every expectation here is hand-computable.

Headline rule under test: with ``cooldown_days=21`` a listing selected on day D
is still cooling on D+21 and may be selected again on D+22 — counted in TRADING
days on the calendar, so a suspension does not shorten the cooldown.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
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
from nooshare_core.strategy.theses.zscore_topn.params import ZScoreTopNParams
from nooshare_core.strategy.theses.thesis import DecisionBatch
from nooshare_core.strategy.theses.zscore_topn.thesis import ZScoreTopNThesis


def _weekday_calendar(count: int, start: date = date(2024, 1, 1)) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _listing(suffix: int) -> str:
    return str(uuid.UUID(int=suffix))


L1, L2, L3, L4 = _listing(1), _listing(2), _listing(3), _listing(4)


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


def _drive_batches(
    thesis: ZScoreTopNThesis,
    listings: list[str],
    days: list[date],
    zscores: dict[date, dict[str, float]],
    missing: set[tuple[str, date]] = frozenset(),
) -> dict[date, DecisionBatch]:
    """Run the thesis day by day, preserving the selection snapshot per day."""
    clock = _clock(listings, days, missing)
    universe = Universe.of(listings)
    out: dict[date, DecisionBatch] = {}
    for day in days:
        context = CrossSectionContext(
            as_of_date=day,
            universe=universe,
            _bar_store=clock.bar_store,
            calendar=clock.calendar,
        )
        features = FeatureSlice(
            trade_date=day,
            column="close_zscore",
            values={
                listing_id: Decimal(str(value))
                for listing_id, value in zscores.get(day, {}).items()
            },
        )
        out[day] = thesis.generate_decision(
            ThesisContext(market=context, features=features)
        )
    return out


def _drive(
    thesis: ZScoreTopNThesis,
    listings: list[str],
    days: list[date],
    zscores: dict[date, dict[str, float]],
    missing: set[tuple[str, date]] = frozenset(),
) -> dict[date, list]:
    batches = _drive_batches(thesis, listings, days, zscores, missing)
    return {day: list(batch.signals) for day, batch in batches.items()}


def _params(**overrides) -> ZScoreTopNParams:
    """Parameters for the single-fixture ranking / cooldown scenarios.

    Every Phase 9-11 parameter is stated explicitly rather than inherited from
    the production defaults (``max_positions=3``, ``hold_days=5``,
    ``verification_window_days=7``). These scenarios were written against a
    contract in which the first valid observation can be selected and a dropped
    target member can exit on the next trading day; they verify ranking,
    threshold, cooldown and data discipline — not the confirmation window or the
    holding period, which have their own tests below. ``max_positions`` follows
    ``top_n`` unless a test overrides it, so ``top_n`` stays the only size cap.
    """
    kwargs: dict = {
        "zscore_type": "close",
        "period": 20,
        "entry_threshold": 2.0,
        "top_n": 2,
        "cooldown_days": 21,
        "stop_loss_pct": None,
        "verification_window_days": 1,
        "hold_days": 1,
    }
    kwargs.update(overrides)
    kwargs.setdefault("max_positions", kwargs["top_n"])
    return ZScoreTopNParams(**kwargs)


def test_thesis_satisfies_the_backtest_contract():
    assert isinstance(ZScoreTopNThesis("srun"), StrategyPlugin)
    assert ZScoreTopNThesis("srun").plugin_id() == "zscore-topn"


# --- threshold -------------------------------------------------------------


def test_threshold_is_strictly_greater():
    days = _weekday_calendar(1)
    zscores = {days[0]: {L1: 2.0, L2: 2.0000001}}
    out = _drive(ZScoreTopNThesis("srun", _params(top_n=5)), [L1, L2], days, zscores)
    assert [s.listing_id for s in out[days[0]]] == [L2]


def test_below_threshold_never_selects():
    days = _weekday_calendar(1)
    out = _drive(
        ZScoreTopNThesis("srun", _params(top_n=5)),
        [L1],
        days,
        {days[0]: {L1: 1.999}},
    )
    assert out[days[0]] == []


# --- ranking and top-N -----------------------------------------------------


def test_ranking_is_score_desc_then_listing_id_asc():
    days = _weekday_calendar(1)
    # L2 and L3 tie on score; the lower listing_id wins the tie.
    zscores = {days[0]: {L1: 5.0, L2: 4.0, L3: 4.0}}
    out = _drive(
        ZScoreTopNThesis("srun", _params(top_n=3)), [L1, L2, L3], days, zscores
    )
    assert [s.listing_id for s in out[days[0]]] == [L1, L2, L3]
    assert [float(s.score) for s in out[days[0]]] == [5.0, 4.0, 4.0]


def test_top_n_truncates_the_ranking():
    days = _weekday_calendar(1)
    zscores = {days[0]: {L1: 9.0, L2: 8.0, L3: 7.0, L4: 6.0}}
    out = _drive(
        ZScoreTopNThesis("srun", _params(top_n=2)), [L1, L2, L3, L4], days, zscores
    )
    assert [s.listing_id for s in out[days[0]]] == [L1, L2]


def test_retained_members_keep_slots_without_new_entries():
    days = _weekday_calendar(2)
    thesis = ZScoreTopNThesis("srun", _params(top_n=2, cooldown_days=5))
    zscores = {
        days[0]: {L1: 9.0, L2: 8.0, L3: 7.0},
        days[1]: {L1: 9.0, L2: 8.0, L3: 7.0},
    }
    batches = _drive_batches(thesis, [L1, L2, L3], days, zscores)
    assert [s.listing_id for s in batches[days[0]].signals] == [L1, L2]
    assert [row.listing_id for row in batches[days[0]].selections] == [L1, L2]
    # Retained members stay in the target and do not emit a second ENTRY.
    assert batches[days[1]].signals == ()
    assert [row.listing_id for row in batches[days[1]].selections] == [L1, L2]


def test_only_selected_listings_update_state():
    """Losing the top-N cut must not start a cooldown."""
    days = _weekday_calendar(2)
    thesis = ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=5))
    zscores = {days[0]: {L1: 9.0, L2: 8.0}, days[1]: {L1: 1.0, L2: 8.0}}
    out = _drive(thesis, [L1, L2], days, zscores)
    assert [s.listing_id for s in out[days[0]]] == [L1]
    # L2 was a candidate but not selected on day 1, so it is free on day 2.
    assert [s.listing_id for s in out[days[1]]] == [L2, L1]
    assert {s.action for s in out[days[1]]} == {SignalAction.ENTRY, SignalAction.EXIT}


# --- cooldown --------------------------------------------------------------


def test_cooldown_boundary_d21_still_cools_d22_is_allowed():
    days = _weekday_calendar(25)
    thesis = ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=21))
    zscores = {
        day: ({L1: 5.0} if day in (days[0], days[22]) else {}) for day in days
    }
    out = _drive(thesis, [L1], days, zscores)

    assert [s.action for s in out[days[0]]] == [SignalAction.ENTRY]
    assert [s.action for s in out[days[1]]] == [SignalAction.EXIT]
    assert out[days[21]] == []  # still cooling / not selected
    assert [s.action for s in out[days[22]]] == [SignalAction.ENTRY]


def test_cooldown_counts_trading_days_not_bars():
    """A 3-day suspension inside the cooldown must not shorten it."""
    days = _weekday_calendar(12)
    halted = {(L1, days[3]), (L1, days[4]), (L1, days[5])}
    zscores = {
        day: ({L1: 5.0} if day in (days[0], days[6]) else {}) for day in days
    }
    out = _drive(
        ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=5)),
        [L1],
        days,
        zscores,
        halted,
    )

    assert [s.action for s in out[days[0]]] == [SignalAction.ENTRY]
    assert [s.action for s in out[days[1]]] == [SignalAction.EXIT]
    # day0 entry; days1..5 cool (calendar days, halt included); day6 free
    assert [s.action for s in out[days[6]]] == [SignalAction.ENTRY]


def test_zero_cooldown_allows_consecutive_days():
    days = _weekday_calendar(3)
    thesis = ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=0))
    zscores = {days[0]: {L1: 5.0}, days[1]: {}, days[2]: {L1: 5.0}}
    out = _drive(thesis, [L1], days, zscores)
    assert [s.action for s in out[days[0]]] == [SignalAction.ENTRY]
    assert [s.action for s in out[days[1]]] == [SignalAction.EXIT]
    assert [s.action for s in out[days[2]]] == [SignalAction.ENTRY]


# --- verification window (Phase 9-11) ---------------------------------------


def test_the_verification_window_needs_n_consecutive_observations():
    """A candidate qualifies only after N consecutive observations above threshold.

    ``verification_window_days`` counts the listing's own feature observations
    on days it was tradable — neither calendar days nor market trading days.
    With the production default of 7, six qualifying observations are not
    enough and the seventh is.
    """
    days = _weekday_calendar(7)
    zscores = {day: {L1: 5.0} for day in days}
    out = _drive(
        ZScoreTopNThesis(
            "srun", _params(top_n=1, cooldown_days=0, verification_window_days=7)
        ),
        [L1],
        days,
        zscores,
    )
    assert [day for day in days if out[day]] == [days[6]]
    assert [s.action for s in out[days[6]]] == [SignalAction.ENTRY]


def test_a_missing_feature_value_breaks_the_verification_window():
    """A tradable day with no published feature is recorded as ``None``.

    ``None`` is an observation that is not above the threshold: it is neither
    counted as confirmation nor skipped over, so a window containing it does
    not confirm the candidate.
    """
    days = _weekday_calendar(6)
    zscores = {
        days[0]: {L1: 5.0},
        days[1]: {L1: 5.0},
        # days[2]: L1 is tradable but has no feature value
        days[3]: {L1: 5.0},
        days[4]: {L1: 5.0},
        days[5]: {L1: 5.0},
    }
    out = _drive(
        ZScoreTopNThesis(
            "srun", _params(top_n=1, cooldown_days=0, verification_window_days=3)
        ),
        [L1],
        days,
        zscores,
    )
    # history: [5, 5, None, 5, 5, 5] — only the last three days form a clean window
    assert [day for day in days if out[day]] == [days[5]]


def test_a_suspended_day_is_not_an_observation_and_does_not_break_the_window():
    """A day without a bar adds nothing to the observation history.

    The window does not advance on a suspended day, and the observations made
    before the suspension remain valid afterwards: it is a missing feature
    value that interrupts the window, not a suspension.
    """
    days = _weekday_calendar(5)
    halted = {(L1, days[2])}
    zscores = {day: {L1: 5.0} for day in days if day != days[2]}
    batches = _drive_batches(
        ZScoreTopNThesis(
            "srun", _params(top_n=1, cooldown_days=0, verification_window_days=3)
        ),
        [L1],
        days,
        zscores,
        halted,
    )
    # Nothing is tradable on days[2]: nothing is observed and nothing fires.
    assert batches[days[2]].signals == ()
    # [days[0], days[1], (suspended), days[3]] is three observations.
    assert [day for day in days if batches[day].signals] == [days[3]]


# --- hold period (Phase 9-11) ------------------------------------------------


def _hold_scenario(drop_from: int) -> dict[date, list]:
    """L1 qualifies from day 0 and stops qualifying on ``days[drop_from]``."""
    days = _weekday_calendar(drop_from + 3)
    zscores = {day: {L1: 5.0} for day in days[:drop_from]}
    thesis = ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=0, hold_days=5))
    return _drive(thesis, [L1], days, zscores)


def test_the_hold_period_blocks_an_exit_until_five_trading_days_after_entry():
    """``hold_days`` is counted in trading days after the entry day.

    The entry day is not counted: ``trading_days_since(entry)`` is the number of
    trading days in ``(entry, as_of]``. A member that leaves the target four
    trading days after entry is still held; one that leaves five trading days
    after entry emits its EXIT.
    """
    held = _hold_scenario(drop_from=4)
    days = sorted(held)
    assert [s.action for s in held[days[0]]] == [SignalAction.ENTRY]
    assert held[days[4]] == []  # entry + 4 trading days: still inside the hold period

    released = _hold_scenario(drop_from=5)
    assert [s.action for s in released[days[0]]] == [SignalAction.ENTRY]
    assert [s.action for s in released[days[5]]] == [SignalAction.EXIT]


def test_the_hold_period_is_counted_in_trading_days_not_in_bars():
    """A suspension produces no bar, but the trading days still elapse."""
    days = _weekday_calendar(6)
    halted = {(L1, day) for day in days[1:5]}
    zscores = {days[0]: {L1: 5.0}, days[5]: {L1: 1.0}}
    out = _drive(
        ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=0, hold_days=5)),
        [L1],
        days,
        zscores,
        halted,
    )
    assert [s.action for s in out[days[0]]] == [SignalAction.ENTRY]
    assert all(out[day] == [] for day in days[1:5])
    # days[5] is entry + 5 trading days although it is the first bar since entry.
    assert [s.action for s in out[days[5]]] == [SignalAction.EXIT]


def test_max_positions_caps_the_target_below_top_n():
    """The target holds at most ``min(top_n, max_positions)`` members."""
    days = _weekday_calendar(1)
    zscores = {days[0]: {L1: 9.0, L2: 8.0, L3: 7.0}}
    batches = _drive_batches(
        ZScoreTopNThesis(
            "srun", _params(top_n=3, max_positions=2, cooldown_days=0)
        ),
        [L1, L2, L3],
        days,
        zscores,
    )
    assert [row.listing_id for row in batches[days[0]].selections] == [L1, L2]


# --- data discipline -------------------------------------------------------


def test_a_missing_feature_value_is_not_zero():
    days = _weekday_calendar(1)
    # L1 has no published z-score that day; L2 does. L1 must not occupy a
    # ranking position at all: a missing value is missing, not 0.0 and not a
    # carry-forward from an earlier day.
    zscores = {days[0]: {L2: 3.0}}
    out = _drive(
        ZScoreTopNThesis("srun", _params(top_n=2)), [L1, L2], days, zscores
    )
    assert [s.listing_id for s in out[days[0]]] == [L2]


def test_a_suspended_listing_is_never_selected():
    days = _weekday_calendar(2)
    halted = {(L1, days[1])}
    zscores = {day: {L1: 9.0} for day in days}
    batches = _drive_batches(
        ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=0)), [L1], days, zscores, halted
    )
    assert len(batches[days[0]].signals) == 1
    # With no tradable listing at all, the previous target is carried forward
    # explicitly; suspension must not liquidate the research target.
    assert batches[days[1]].signals == ()
    assert [row.listing_id for row in batches[days[1]].selections] == [L1]


def test_entry_only_and_score_is_quantized():
    days = _weekday_calendar(1)
    zscores = {days[0]: {L1: 3.14159265358979}}
    out = _drive(ZScoreTopNThesis("srun", _params(top_n=1)), [L1], days, zscores)
    signal = out[days[0]][0]
    assert signal.action == SignalAction.ENTRY
    assert signal.strategy_run_id == "srun"
    assert signal.signal_date == days[0]
    assert signal.score == float(Decimal(str(signal.score)).quantize(Decimal("0.00000001")))
    assert signal.reason.startswith("zscore_topn:rank=1:close_zscore_20>2.0")


# --- state -----------------------------------------------------------------


def test_state_is_isolated_between_runs():
    days = _weekday_calendar(3)
    zscores = {day: {L1: 5.0} for day in days}

    first = _drive(
        ZScoreTopNThesis("srun-a", _params(top_n=1, cooldown_days=1)), [L1], days, zscores
    )
    second = _drive(
        ZScoreTopNThesis("srun-b", _params(top_n=1, cooldown_days=1)), [L1], days, zscores
    )
    assert [day for day in days if first[day]] == [day for day in days if second[day]]
    assert [s.strategy_run_id for day in days for s in first[day]] == ["srun-a"]
    assert [s.strategy_run_id for day in days for s in second[day]] == ["srun-b"]


def test_state_snapshot_is_serialisable():
    days = _weekday_calendar(2)
    thesis = ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=0))
    _drive(thesis, [L1, L2], days, {day: {L1: 5.0, L2: 4.0} for day in days})
    snapshot = thesis.state_snapshot()
    assert snapshot == {
        "last_entry": {L1: days[0].isoformat()},
        "entry_prices": {},
        "entry_dates": {L1: days[0].isoformat()},
        "zscore_history": {
            L1: [5.0, 5.0],
            L2: [4.0, 4.0],
        },
    }


def test_calendar_coverage_start_is_the_earliest_restored_entry():
    """The restored state declares how far back the Host calendar must reach."""
    thesis = ZScoreTopNThesis("srun", _params(top_n=1, cooldown_days=5))
    assert thesis.calendar_coverage_start() is None
    thesis.restore_state(
        {
            "last_entry": {
                L1: date(2024, 1, 10).isoformat(),
                L2: date(2024, 1, 3).isoformat(),
            },
            "previous_selection": [L1, L2],
        }
    )
    assert thesis.calendar_coverage_start() == date(2024, 1, 3)


# --- params ----------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides, match",
    [
        ({"top_n": 0}, "top_n must be >= 1"),
        ({"cooldown_days": -1}, "cooldown_days must be >= 0"),
        ({"entry_threshold": 0}, "entry_threshold must be > 0"),
        ({"period": 1}, "period must be >= 2"),
        ({"zscore_type": "rsi"}, "zscore_type must be"),
        ({"max_positions": 0}, "max_positions must be >= 1"),
        ({"hold_days": 0}, "hold_days must be >= 1"),
        ({"verification_window_days": 0}, "verification_window_days must be >= 1"),
    ],
)
def test_invalid_params_are_refused_at_construction(overrides, match):
    with pytest.raises(ValueError, match=match):
        _params(**overrides)


def test_params_declare_the_feature_request():
    """The canonical snapshot is the complete schema v3 parameter set."""
    params = _params(zscore_type="volume", period=5)
    request = params.feature_request(
        Universe.of([L1, L2]), date(2024, 1, 1), date(2024, 1, 31)
    )
    assert request.product == "indicators.listing_zscore"
    assert request.column == "volume_zscore"
    assert request.period == 5
    assert request.listing_ids == (L1, L2)
    assert params.canonical() == {
        "zscore_type": "volume",
        "period": 5,
        "entry_threshold": 2.0,
        "top_n": 2,
        "cooldown_days": 21,
        "stop_loss_pct": None,
        "max_positions": 2,
        "hold_days": 1,
        "verification_window_days": 1,
    }
    assert params.schema_version == "3"


def test_production_defaults_are_the_accepted_phase_9_11_values():
    """The accepted production defaults are pinned here, never inherited silently.

    A change to any of these values is a contract change, not a fixture
    adjustment.
    """
    defaults = ZScoreTopNParams()
    assert defaults.schema_version == "3"
    assert defaults.max_positions == 3
    assert defaults.hold_days == 5
    assert defaults.verification_window_days == 7
    assert defaults.stop_loss_pct is None
    assert set(defaults.canonical()) == {
        "zscore_type",
        "period",
        "entry_threshold",
        "top_n",
        "cooldown_days",
        "stop_loss_pct",
        "max_positions",
        "hold_days",
        "verification_window_days",
    }
