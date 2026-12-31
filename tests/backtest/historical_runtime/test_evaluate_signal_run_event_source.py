"""Task-level evaluation Universe / cohort / calendar wiring tests."""

from __future__ import annotations

import importlib
from datetime import date, timedelta
from decimal import Decimal

import pytest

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
from nooshare_core.backtest.historical_runtime.pg import StrategyRunEventEvidence
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.tasks.evaluate_signal_run import evaluate_signal_run
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

A = "00000000-0000-0000-0000-000000000001"
B = "00000000-0000-0000-0000-000000000002"
SRUN = "srun-task-event"
DAYS = [date(2024, 1, 2) + timedelta(days=i) for i in range(20)]


def _clock() -> DailyClock:
    bars = [
        Bar(
            listing_id=A,
            trade_date=day,
            open=Decimal(10 + index),
            high=Decimal(10 + index),
            low=Decimal(10 + index),
            close=Decimal(10 + index),
            volume=1000,
        )
        for index, day in enumerate(DAYS)
    ]
    return seal_test_clock(
        DailyClock(
            calendar=TradingCalendar(list(DAYS)),
            bar_store=DailyBarStore(bars),
            source_product=SOURCE_HFQ,
            calendar_source="official",
        ),
        source_product=SOURCE_HFQ,
        calendar_source="official",
    )


def _dataset(listing: str = A) -> SignalDataset:
    return SignalDataset.of(
        [Signal(SRUN, listing, DAYS[0], SignalAction.ENTRY)],
        strategy_run_id=SRUN,
    )


def _record(
    *,
    event_id: str,
    event_type: str,
    category: str,
    chain_id: str | None,
    listing_id: str,
    day: date,
    published_start: date,
    ledger_index: int | None = None,
    signal: bool = False,
    is_origin: bool = False,
    terminal_status: str | None = None,
) -> dict[str, object]:
    record: dict[str, object] = {
        "event_id": event_id,
        "event_type": event_type,
        "category": category,
        "chain_id": chain_id,
        "listing_id": listing_id,
        "event_date": day.isoformat(),
        "window": "warmup" if day < published_start else "published",
        "reason": f"{category}:{event_type}",
        "details": {},
        "arm": "ZAP",
        "signal_emitted": signal,
        "signal_stage": event_type if signal else None,
        "signal_date": day.isoformat() if signal else None,
        "terminal_status": terminal_status,
    }
    if ledger_index is not None:
        record["ledger_index"] = ledger_index
    if category == "stage":
        record.update(
            {
                "stage": event_type,
                "is_chain_origin": is_origin,
                "chain_origin": "Z_CANDIDATE",
                "chain_origin_date": DAYS[0].isoformat(),
                "z_date": DAYS[0].isoformat() if event_type == "Z_CANDIDATE" else None,
                "z_candidate_date": (
                    DAYS[0].isoformat() if event_type == "Z_CANDIDATE" else None
                ),
                "activity_date": (
                    DAYS[1].isoformat() if event_type == "ACTIVITY_ONSET" else None
                ),
                "activity_onset_date": (
                    DAYS[1].isoformat() if event_type == "ACTIVITY_ONSET" else None
                ),
                "price_confirmation_date": (
                    DAYS[2].isoformat() if event_type == "PRICE_CONFIRMATION" else None
                ),
                "activity_lag": 1 if event_type == "ACTIVITY_ONSET" else None,
                "price_lag": 1 if event_type == "PRICE_CONFIRMATION" else None,
                "opposing_price": False,
            }
        )
    return record


def _stage_evidence(
    listing: str = A,
    *,
    frozen_listing_ids: tuple[str, ...] = (A,),
    universe_dataset_id: str | None = None,
) -> dict[str, object]:
    published_start = DAYS[1]
    chain_id = "chain-task"
    records = [
        _record(
            event_id="chain-task-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id=chain_id,
            listing_id=listing,
            day=DAYS[0],
            published_start=published_start,
            ledger_index=0,
            is_origin=True,
        ),
        _record(
            event_id="chain-task-a",
            event_type="ACTIVITY_ONSET",
            category="stage",
            chain_id=chain_id,
            listing_id=listing,
            day=DAYS[1],
            published_start=published_start,
            ledger_index=1,
        ),
        _record(
            event_id="chain-task-p",
            event_type="PRICE_CONFIRMATION",
            category="stage",
            chain_id=chain_id,
            listing_id=listing,
            day=DAYS[2],
            published_start=published_start,
            ledger_index=2,
            signal=True,
        ),
        _record(
            event_id="chain-task-t",
            event_type="PRICE_CONFIRMED",
            category="terminal",
            chain_id=chain_id,
            listing_id=listing,
            day=DAYS[2],
            published_start=published_start,
            ledger_index=3,
            terminal_status="PRICE_CONFIRMED",
        ),
    ]
    chain = {
        "event_id": chain_id,
        "chain_id": chain_id,
        "listing_id": listing,
        "event_date": DAYS[0].isoformat(),
        "strategy_family": "zscore-activity-price",
        "chain_origin": "Z_CANDIDATE",
        "opened_window": "warmup",
        "crossed_published_boundary": True,
        "z_date": DAYS[0].isoformat(),
        "z_candidate_date": DAYS[0].isoformat(),
        "activity_date": DAYS[1].isoformat(),
        "activity_onset_date": DAYS[1].isoformat(),
        "price_confirmation_date": DAYS[2].isoformat(),
        "terminal_status": "PRICE_CONFIRMED",
        "terminal_date": DAYS[2].isoformat(),
        "terminal_window": "published",
        "open_at_run_end": False,
        "signal_emitted": True,
        "signal_stage": "PRICE_CONFIRMATION",
        "signal_date": DAYS[2].isoformat(),
    }
    return {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "zscore-activity-price",
        "arm": "ZAP",
        "published_window_start_date": published_start.isoformat(),
        "cohort_window": {
            "start_date": DAYS[0].isoformat(),
            "end_date": DAYS[5].isoformat(),
        },
        "driven_window": {
            "start_date": date(2023, 12, 1).isoformat(),
            "end_date": DAYS[5].isoformat(),
        },
        "universe_listing_ids": list(frozen_listing_ids),
        "universe_dataset_id": universe_dataset_id,
        "events": [chain],
        "event_records": records,
    }


def _event_source(
    evidence: dict[str, object],
    *,
    frozen_listing_ids: tuple[str, ...] = (A,),
    universe_dataset_id: str | None = None,
    plugin_id: str = "zscore-activity-price",
) -> StrategyRunEventEvidence:
    if plugin_id == "change-point-onset":
        return StrategyRunEventEvidence(
            strategy_run_id=SRUN,
            plugin_id=plugin_id,
            plugin_version="0.1.0",
            event_evidence=evidence,
            input_fingerprints=({"kind": "feature"},),
        )
    return StrategyRunEventEvidence(
        strategy_run_id=SRUN,
        plugin_id=plugin_id,
        plugin_version="0.1.0",
        event_evidence=evidence,
        input_fingerprints=({"kind": "feature"},),
        universe_listing_ids=frozen_listing_ids,
        universe_dataset_id=universe_dataset_id,
        universe_membership_hash="a" * 64,
        universe_start_date=DAYS[0],
        universe_end_date=DAYS[-1],
        universe_intervals=tuple(
            (listing, DAYS[0].isoformat(), None) for listing in frozen_listing_ids
        ),
    )


def _install_task_mocks(
    monkeypatch,
    *,
    event_source: StrategyRunEventEvidence | None,
    dataset: SignalDataset | None = None,
):
    task_module = importlib.import_module("nooshare_core.backtest.tasks.evaluate_signal_run")
    dataset = dataset or _dataset()
    clock = _clock()
    ref = StrategyRunRef(SRUN, dataset.schema_version, dataset.content_hash())
    calls: dict[str, object] = {"published": []}

    class _Reader:
        def __init__(self, db_url: str) -> None:
            self.db_url = db_url

        def read_strategy_run_ref(self, strategy_run_id: str) -> StrategyRunRef:
            return ref

        def read(self, strategy_run_id: str) -> SignalDataset:
            return dataset

        def read_strategy_run_event_evidence(self, strategy_run_id: str):
            return event_source

    class _Session:
        def input_fingerprint(self) -> None:
            return None

    def fake_load(db_url, universe, start, end, source_product, **kwargs):
        calls["load_universe"] = tuple(universe.listing_ids)
        calls["load_args"] = (start, end, source_product, kwargs)
        return clock

    def fake_open(clock_arg, universe, start, end, source_product, **kwargs):
        calls["open_universe"] = tuple(universe.listing_ids)
        calls["open_args"] = (start, end, source_product, kwargs)
        return _Session()

    def fake_publish(db_url: str, result) -> EvaluationPublication:
        calls["published"].append(result)
        return EvaluationPublication(result.evaluation_run_id, "published", "digest", 1, 1)

    monkeypatch.setattr(task_module, "PgSignalDatasetReader", _Reader)
    monkeypatch.setattr(task_module, "load_multi_clock", fake_load)
    monkeypatch.setattr(task_module, "open_multi_session", fake_open)
    monkeypatch.setattr(task_module, "publish_signal_evaluation", fake_publish)
    return calls


def test_task_uses_frozen_strategy_universe_and_cohort_and_calendar_start(monkeypatch) -> None:
    evidence = _stage_evidence()
    source = _event_source(evidence, frozen_listing_ids=(A,))
    calls = _install_task_mocks(monkeypatch, event_source=source)
    outcome = evaluate_signal_run(
        "postgresql://unused",
        SRUN,
        evaluation_run_id="task-event-1",
        horizons=(1,),
    )
    assert calls["load_universe"] == (A,)
    assert calls["open_universe"] == (A,)
    assert calls["load_args"][0] == DAYS[0]
    assert calls["load_args"][1] > DAYS[5]
    assert calls["load_args"][3]["calendar_start"] == date(2023, 12, 1)
    assert calls["open_args"][3]["calendar_start"] == date(2023, 12, 1)
    assert outcome.result.cohort_window == (DAYS[0], DAYS[5])
    # Cross-sectional signal quality is returned separately from raw forward
    # returns and from portfolio-account facts. This one-signal fixture is too
    # small for a cross-section and its score is intentionally absent.
    quality = outcome.signal_quality.summary_for(1)
    assert quality is not None
    assert quality.candidate_count == 1
    assert quality.no_score_count == 1
    assert quality.eligible_day_count == 0
    assert "signal_quality h=" in outcome.summary()
    event_result = outcome.result.event_evaluation
    assert event_result is not None
    assert event_result["source"]["strategy_run_id"] == SRUN
    # The warmup-origin/publication chain is preserved but statistically paused
    # pending Design Owner semantics rather than silently included.
    z_summary = next(
        item
        for item in event_result["horizon_summaries"]
        if item["event_type"] == "Z_CANDIDATE"
    )
    assert z_summary["observation_status_counts"] == {"WARMUP_WINDOW": 1}
    assert event_result["stage_funnel"]["pending_owner_semantics"]["chain_count"] == 1


def test_task_explicit_listing_ids_narrow_frozen_universe(monkeypatch) -> None:
    evidence = _stage_evidence(frozen_listing_ids=(A, B))
    source = _event_source(evidence, frozen_listing_ids=(A, B))
    calls = _install_task_mocks(monkeypatch, event_source=source)
    outcome = evaluate_signal_run(
        "postgresql://unused",
        SRUN,
        evaluation_run_id="task-event-2",
        horizons=(1,),
        listing_ids=(A,),
    )
    assert calls["load_universe"] == (A,)
    assert outcome.result.universe_size == 1
    # An event listing outside the explicit study Universe stays in the
    # denominator as OUT_OF_UNIVERSE through the per-date callback.
    assert outcome.result.event_evaluation is not None


def test_task_legacy_event_source_without_frozen_membership_fails_closed(monkeypatch) -> None:
    evidence = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "change-point-onset",
        "arm": "E",
        "activity_triggers": [
            {
                "event_id": "legacy-a",
                "event_type": "ACTIVITY_TRIGGER",
                "listing_id": A,
                "event_date": DAYS[0].isoformat(),
                "status": "PRICE_CONFIRMED",
            }
        ],
        "candidate_events": [],
    }
    source = _event_source(evidence, plugin_id="change-point-onset")
    _install_task_mocks(monkeypatch, event_source=source)
    with pytest.raises(Exception, match="no frozen Universe membership"):
        evaluate_signal_run(
            "postgresql://unused",
            SRUN,
            evaluation_run_id="task-event-3",
            horizons=(1,),
        )


def test_task_legacy_event_source_accepts_explicit_universe(monkeypatch) -> None:
    evidence = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "change-point-onset",
        "arm": "E",
        "activity_triggers": [
            {
                "event_id": "legacy-a",
                "event_type": "ACTIVITY_TRIGGER",
                "listing_id": A,
                "event_date": DAYS[0].isoformat(),
                "status": "PRICE_CONFIRMED",
            }
        ],
        "candidate_events": [],
    }
    source = _event_source(evidence, plugin_id="change-point-onset")
    calls = _install_task_mocks(monkeypatch, event_source=source)
    outcome = evaluate_signal_run(
        "postgresql://unused",
        SRUN,
        evaluation_run_id="task-event-4",
        horizons=(1,),
        listing_ids=(A,),
    )
    assert calls["load_universe"] == (A,)
    assert outcome.result.event_evaluation is not None
    assert outcome.result.event_evaluation["event_count"] == 1
