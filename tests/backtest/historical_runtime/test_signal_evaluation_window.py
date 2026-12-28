"""Signal Evaluation window correctness regression tests.

Two independent windows must never be conflated:

  * Signal Cohort Window  — inclusive ``[start_date, end_date]`` filter on
    ``signal_date``; it decides which signals belong to this study sample.
  * Observation / Maturity Window — the loaded official trading calendar that
    supplies future prices for forward returns. It may extend past the cohort
    end and must never be truncated by ``end_date``.

Every expectation is hand-computed from the fixture closes.
"""

from __future__ import annotations

import importlib
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.evaluation_store import EvaluationPublication
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ
from nooshare_core.backtest.historical_runtime.models import (
    Bar,
    Signal,
    SignalAction,
    StrategyRunRef,
)
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.signal_evaluation import (
    STATUS_NO_BAR,
    STATUS_NO_REFERENCE,
    STATUS_NOT_MATURED,
    STATUS_OK,
    EvaluationConfig,
    evaluate_signal_dataset,
)
from nooshare_core.backtest.tasks.evaluate_signal_run import evaluate_signal_run
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

SRUN = "srun-window"
LISTING = "000001.SZ"

# Eight official trading days; closes are 10..17 so every return is hand-checkable.
DAYS = [
    date(2024, 1, 2),
    date(2024, 1, 3),
    date(2024, 1, 4),
    date(2024, 1, 5),
    date(2024, 1, 8),
    date(2024, 1, 9),
    date(2024, 1, 10),
    date(2024, 1, 11),
]
CLOSES = [Decimal(n) for n in range(10, 18)]


def _clock(
    days: list[date] = DAYS,
    closes: list[Decimal] | None = None,
    *,
    calendar_days: list[date] | None = None,
    missing: set[date] | None = None,
) -> DailyClock:
    if closes is None:
        price_by_day = dict(zip(DAYS, CLOSES, strict=True))
        prices = [price_by_day[day] for day in days]
    else:
        prices = closes
    missing = missing or set()
    bars = [
        Bar(
            listing_id=LISTING,
            trade_date=day,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=1000,
        )
        for day, price in zip(days, prices, strict=True)
        if day not in missing
    ]
    calendar = TradingCalendar(calendar_days or days)
    return seal_test_clock(
        DailyClock(
            calendar=calendar,
            bar_store=DailyBarStore(bars),
            source_product=SOURCE_HFQ,
            calendar_source="official",
        ),
        source_product=SOURCE_HFQ,
        calendar_source="official",
    )


def _dataset(*signals: Signal) -> SignalDataset:
    return SignalDataset.of(list(signals), strategy_run_id=SRUN)


def _signal(day: date, action: SignalAction = SignalAction.ENTRY) -> Signal:
    return Signal(SRUN, LISTING, day, action)


def test_1_signal_before_cohort_window_is_not_included() -> None:
    dataset = _dataset(_signal(DAYS[0]), _signal(DAYS[1]))
    result = evaluate_signal_dataset(
        dataset,
        _clock(),
        evaluation_run_id="win-1",
        config=EvaluationConfig(horizons=(1,)),
        start_date=DAYS[1],
        end_date=DAYS[3],
    )
    assert {row.signal_date for row in result.rows} == {DAYS[1]}
    assert result.signal_count == 1


def test_2_signal_after_cohort_window_is_not_included() -> None:
    dataset = _dataset(_signal(DAYS[1]), _signal(DAYS[5]))
    result = evaluate_signal_dataset(
        dataset,
        _clock(),
        evaluation_run_id="win-2",
        config=EvaluationConfig(horizons=(1,)),
        start_date=DAYS[0],
        end_date=DAYS[3],
    )
    assert {row.signal_date for row in result.rows} == {DAYS[1]}
    assert result.signal_count == 1


def test_3_signal_on_last_cohort_day_matures_on_horizon() -> None:
    clock = _clock(days=DAYS[:5])  # observation data ends DAYS[4] = Jan 8
    dataset = _dataset(_signal(DAYS[3]))
    result = evaluate_signal_dataset(
        dataset,
        clock,
        evaluation_run_id="win-3",
        config=EvaluationConfig(horizons=(1, 2)),
        start_date=DAYS[0],
        end_date=DAYS[3],  # cohort ends Jan 5; Jan 8 is still observable
    )
    by_horizon = {row.horizon_days: row for row in result.rows}
    assert by_horizon[1].status == STATUS_OK
    assert by_horizon[1].observation_date == DAYS[4]
    assert by_horizon[1].forward_return == Decimal("0.076923")  # 14/13 - 1
    assert by_horizon[2].status == STATUS_NOT_MATURED
    assert by_horizon[2].observation_date is None


def test_4_signal_without_enough_observation_days_is_not_matured() -> None:
    clock = _clock(days=DAYS[:5])
    dataset = _dataset(_signal(DAYS[4]))  # last loaded trading day
    result = evaluate_signal_dataset(
        dataset,
        clock,
        evaluation_run_id="win-4",
        config=EvaluationConfig(horizons=(1,)),
        start_date=DAYS[0],
        end_date=DAYS[4],
    )
    row = result.rows[0]
    assert row.status == STATUS_NOT_MATURED
    assert row.reference_price == Decimal("14")
    assert row.observation_date is None
    assert row.forward_return is None
    summary = result.summary_for(1)
    assert summary is not None and summary.exclusions == {STATUS_NOT_MATURED: 1}
    assert summary.sample_count == 0


def test_5_missing_future_bar_is_no_bar_without_forward_fill_or_skip() -> None:
    clock = _clock(missing={DAYS[2]})  # Jan 4 is an official day with no bar
    dataset = _dataset(_signal(DAYS[1]))
    result = evaluate_signal_dataset(
        dataset,
        clock,
        evaluation_run_id="win-5",
        config=EvaluationConfig(horizons=(1, 2)),
        start_date=DAYS[0],
        end_date=DAYS[3],
    )
    by_horizon = {row.horizon_days: row for row in result.rows}
    assert by_horizon[1].status == STATUS_NO_BAR
    assert by_horizon[1].observation_date == DAYS[2]
    assert by_horizon[1].observation_price is None
    assert by_horizon[1].forward_return is None
    # Horizon 2 is still the next official day (Jan 5), never Jan 4's fill or Jan 8.
    assert by_horizon[2].status == STATUS_OK
    assert by_horizon[2].observation_date == DAYS[3]
    assert by_horizon[2].forward_return == Decimal("0.181818")  # 13/11 - 1


def test_6_signal_outside_cohort_with_enough_future_data_is_not_included() -> None:
    dataset = _dataset(_signal(DAYS[0]), _signal(DAYS[3]))
    result = evaluate_signal_dataset(
        dataset,
        _clock(),
        evaluation_run_id="win-6",
        config=EvaluationConfig(horizons=(1,)),
        start_date=DAYS[2],
        end_date=DAYS[4],
    )
    assert len(result.rows) == 1
    assert result.rows[0].signal_date == DAYS[3]
    assert result.rows[0].status == STATUS_OK


def test_7_full_and_partial_datasets_yield_the_same_local_evaluation() -> None:
    full_dataset = _dataset(_signal(DAYS[0]), _signal(DAYS[3]), _signal(DAYS[5]))
    partial_dataset = _dataset(_signal(DAYS[3]), _signal(DAYS[5]))
    clock = _clock()
    config = EvaluationConfig(horizons=(1, 2))

    full = evaluate_signal_dataset(
        full_dataset,
        clock,
        evaluation_run_id="win-7-full",
        config=config,
        start_date=DAYS[3],
        end_date=DAYS[5],
    )
    partial = evaluate_signal_dataset(
        partial_dataset,
        clock,
        evaluation_run_id="win-7-partial",
        config=config,
        start_date=DAYS[3],
        end_date=DAYS[5],
    )

    def local_rows(result):
        return [
            (
                row.listing_id,
                row.signal_date,
                row.horizon_days,
                row.status,
                row.reference_date,
                row.reference_price,
                row.observation_date,
                row.observation_price,
                row.forward_return,
            )
            for row in result.rows
        ]

    assert local_rows(full) == local_rows(partial)
    assert [s.as_dict() for s in full.summaries] == [s.as_dict() for s in partial.summaries]
    assert full.signal_count == partial.signal_count == 2
    assert full.row_count == partial.row_count == 4


def test_8_cohort_end_does_not_truncate_observation_window() -> None:
    dataset = _dataset(_signal(DAYS[3]))
    result = evaluate_signal_dataset(
        dataset,
        _clock(),
        evaluation_run_id="win-8",
        config=EvaluationConfig(horizons=(1, 2, 3, 4, 5)),
        start_date=DAYS[0],
        end_date=DAYS[3],  # cohort stops Jan 5; bars through Jan 11 remain loaded
    )
    by_horizon = {row.horizon_days: row for row in result.rows}
    assert [by_horizon[h].status for h in (1, 2, 3, 4)] == [STATUS_OK] * 4
    assert by_horizon[4].observation_date == DAYS[7]
    assert by_horizon[5].status == STATUS_NOT_MATURED
    # start_date likewise only narrows the sample, not the loaded observation range.
    start_only = evaluate_signal_dataset(
        dataset,
        _clock(),
        evaluation_run_id="win-8-start",
        config=EvaluationConfig(horizons=(4,)),
        start_date=DAYS[1],
        end_date=DAYS[3],
    )
    assert start_only.rows[0].status == STATUS_OK
    assert start_only.rows[0].observation_date == DAYS[7]


def test_9_result_metadata_records_cohort_and_observation_windows_separately() -> None:
    result = evaluate_signal_dataset(
        _dataset(_signal(DAYS[3])),
        _clock(),
        evaluation_run_id="win-9",
        config=EvaluationConfig(horizons=(1,)),
        start_date=DAYS[1],
        end_date=DAYS[3],
    )
    assert (result.start_date, result.end_date) == (DAYS[1], DAYS[3])
    assert (result.cohort_start_date, result.cohort_end_date) == (DAYS[1], DAYS[3])
    assert (result.observation_start_date, result.observation_end_date) == (DAYS[0], DAYS[7])
    payload = result.to_dict()
    assert payload["cohort_window"] == {
        "start_date": DAYS[1].isoformat(),
        "end_date": DAYS[3].isoformat(),
    }
    assert payload["observation_window"] == {
        "start_date": DAYS[0].isoformat(),
        "end_date": DAYS[7].isoformat(),
    }


def test_10_future_perturbation_does_not_change_past_signals_or_returns() -> None:
    perturbed_closes = CLOSES[:4] + [value * Decimal("7") for value in CLOSES[4:]]
    original = _clock()
    perturbed = _clock(closes=perturbed_closes)
    dataset = _dataset(_signal(DAYS[0]), _signal(DAYS[1]), _signal(DAYS[2]))
    config = EvaluationConfig(horizons=(1,))
    first = evaluate_signal_dataset(
        dataset,
        original,
        evaluation_run_id="win-10-a",
        config=config,
        start_date=DAYS[0],
        end_date=DAYS[2],
    )
    second = evaluate_signal_dataset(
        dataset,
        perturbed,
        evaluation_run_id="win-10-a",
        config=config,
        start_date=DAYS[0],
        end_date=DAYS[2],
    )
    # Every observation here closes on or before the perturbation cutoff (Jan 5).
    assert [row.status for row in first.rows] == [STATUS_OK, STATUS_OK, STATUS_OK]
    assert first.rows == second.rows
    assert first.rows[0].forward_return == Decimal("0.100000")  # 11/10 - 1
    assert first.rows[1].forward_return == Decimal("0.090909")  # 12/11 - 1
    assert first.rows[2].forward_return == Decimal("0.083333")  # 13/12 - 1


def test_11_missing_reference_bar_keeps_no_reference_status() -> None:
    clock = _clock(missing={DAYS[2]})
    result = evaluate_signal_dataset(
        _dataset(_signal(DAYS[2])),
        clock,
        evaluation_run_id="win-11",
        config=EvaluationConfig(horizons=(1,)),
        start_date=DAYS[0],
        end_date=DAYS[3],
    )
    row = result.rows[0]
    assert row.status == STATUS_NO_REFERENCE
    assert row.reference_price is None
    assert row.forward_return is None
    summary = result.summary_for(1)
    assert summary is not None and summary.exclusions == {STATUS_NO_REFERENCE: 1}


def test_12_task_passes_cohort_end_and_keeps_observation_window(monkeypatch) -> None:
    task_module = importlib.import_module("nooshare_core.backtest.tasks.evaluate_signal_run")
    dataset = _dataset(_signal(DAYS[0]), _signal(DAYS[3]))
    clock = _clock()
    ref = StrategyRunRef(SRUN, dataset.schema_version, dataset.content_hash())
    published = []

    class _Reader:
        def __init__(self, db_url: str) -> None:
            self.db_url = db_url

        def read_strategy_run_ref(self, strategy_run_id: str) -> StrategyRunRef:
            return ref

        def read(self, strategy_run_id: str) -> SignalDataset:
            return dataset

        def read_strategy_run_event_evidence(self, strategy_run_id: str):
            return None

    class _Session:
        def input_fingerprint(self) -> None:
            return None

    def fake_publish(db_url: str, result) -> EvaluationPublication:
        published.append(result)
        return EvaluationPublication(result.evaluation_run_id, "published", "digest", 1, 1)

    monkeypatch.setattr(task_module, "PgSignalDatasetReader", _Reader)
    monkeypatch.setattr(task_module, "load_multi_clock", lambda *a, **k: clock)
    monkeypatch.setattr(task_module, "open_multi_session", lambda *a, **k: _Session())
    monkeypatch.setattr(task_module, "publish_signal_evaluation", fake_publish)

    outcome = evaluate_signal_run(
        "postgresql://unused",
        SRUN,
        evaluation_run_id="win-task",
        horizons=(1,),
        start_date=DAYS[0],
        end_date=DAYS[2],
    )
    # Signature after DAYS[2] on DAYS[3] is excluded by end_date, even though
    # DAYS[3] is loaded and inside the observation window.
    assert {row.signal_date for row in outcome.result.rows} == {DAYS[0]}
    assert outcome.result.cohort_window == (DAYS[0], DAYS[2])
    assert outcome.result.observation_window == (DAYS[0], DAYS[7])
    assert published == [outcome.result]
    text = outcome.summary()
    assert f"cohort_window: {DAYS[0]} .. {DAYS[2]}" in text
    assert f"observation_window: {DAYS[0]} .. {DAYS[7]}" in text
