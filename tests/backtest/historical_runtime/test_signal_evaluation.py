"""Signal Evaluation acceptance: research-only forward returns, honest exclusions.

Expectations are hand-computed from the fixture prices. The fixture's HFQ series
is exactly 2x Raw, so a return computed on the wrong price convention would show
up as a different number, not merely a different label.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import date
from decimal import Decimal

import pytest

import nooshare_core.backtest.historical_runtime.signal_evaluation as evaluation_module
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ
from nooshare_core.backtest.historical_runtime.models import Bar, Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.signal_evaluation import (
    STATUS_NO_BAR,
    STATUS_NOT_MATURED,
    STATUS_OK,
    EvaluationConfig,
    SignalForwardReturn,
    _summarize_horizon,
    evaluate_signal_dataset,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.historical_runtime.cpo_event_evaluation import (
    STATUS_OUT_OF_UNIVERSE,
    evaluate_strategy_event_evidence,
    normalize_strategy_event_rows,
)
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_LISTING,
    B0_START,
    build_dual_series_fixture,
)
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

SRUN = "srun-evaluation"


def _dataset(*signals: Signal) -> SignalDataset:
    return SignalDataset.of(list(signals), strategy_run_id=SRUN)


def _signal(day: date, action: SignalAction = SignalAction.ENTRY, listing: str = B0_LISTING):
    return Signal(SRUN, listing, day, action)


def test_forward_returns_use_the_research_convention_and_official_calendar() -> None:
    """HFQ research prices; horizons counted in official trading days.

    Fixture: official days Jan02 Jan03 Jan04(no bar) Jan05 Jan08; HFQ closes are
    20, 22, --, 26, 28. A signal decided Jan02 has reference 20.
    """
    dual = build_dual_series_fixture()
    research = dual.research_clock()
    config = EvaluationConfig(horizons=(1, 2, 3, 5))
    result = evaluate_signal_dataset(
        _dataset(_signal(date(2024, 1, 2))),
        research,
        evaluation_run_id="eval-1",
        config=config,
        start_date=B0_START,
        end_date=B0_END,
    )

    by_horizon = {row.horizon_days: row for row in result.rows}
    assert by_horizon[1].status == STATUS_OK
    assert by_horizon[1].reference_price == Decimal("20")
    assert by_horizon[1].observation_date == date(2024, 1, 3)
    assert by_horizon[1].observation_price == Decimal("22")
    assert by_horizon[1].forward_return == Decimal("0.100000")  # 22/20 - 1, HFQ

    # the bar-less official day is an exclusion; the horizon is NOT walked to Jan05
    assert by_horizon[2].status == STATUS_NO_BAR
    assert by_horizon[2].observation_date == date(2024, 1, 4)
    assert by_horizon[2].forward_return is None

    assert by_horizon[3].status == STATUS_OK
    assert by_horizon[3].observation_date == date(2024, 1, 5)
    assert by_horizon[3].forward_return == Decimal("0.300000")  # 26/20 - 1

    # beyond the loaded window: not matured, never zero
    assert by_horizon[5].status == STATUS_NOT_MATURED
    assert by_horizon[5].observation_date is None


def test_statistics_use_each_horizon_own_sample_and_count_exclusions() -> None:
    dual = build_dual_series_fixture()
    result = evaluate_signal_dataset(
        _dataset(_signal(date(2024, 1, 2))),
        dual.research_clock(),
        evaluation_run_id="eval-2",
        config=EvaluationConfig(horizons=(1, 2, 3, 5)),
        start_date=B0_START,
        end_date=B0_END,
    )
    h1 = result.summary_for(1)
    assert h1 is not None and h1.sample_count == 1 and h1.excluded_count == 0
    assert h1.mean_return == Decimal("0.100000")
    assert h1.median_return == Decimal("0.100000")
    assert h1.win_rate == Decimal("1.000000")
    assert h1.p10_return == Decimal("0.100000")
    assert h1.p25_return == Decimal("0.100000")
    assert h1.mean_ci_lower is None  # one listing cluster cannot estimate between-cluster uncertainty
    assert h1.bootstrap_cluster_count == 1

    h2 = result.summary_for(2)
    assert h2 is not None and h2.sample_count == 0 and h2.excluded_count == 1
    assert h2.exclusions == {STATUS_NO_BAR: 1}
    assert h2.mean_return is None and h2.win_rate is None  # no fabricated statistic

    h5 = result.summary_for(5)
    assert h5 is not None and h5.exclusions == {STATUS_NOT_MATURED: 1}


def test_win_rate_and_median_over_a_mixed_sample() -> None:
    """Two signals, same horizon, opposite outcomes: mean/median/win rate by hand."""
    days = [date(2024, 3, 1), date(2024, 3, 4), date(2024, 3, 5)]
    closes = [Decimal("10"), Decimal("12"), Decimal("9")]
    bars = [
        Bar(
            listing_id=B0_LISTING,
            trade_date=day,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1000,
        )
        for day, close in zip(days, closes, strict=True)
    ]
    clock = seal_test_clock(
        DailyClock(
            calendar=TradingCalendar(list(days)),
            bar_store=DailyBarStore(bars),
            source_product=SOURCE_HFQ,
            calendar_source="official",
        ),
        source_product=SOURCE_HFQ,
        calendar_source="official",
    )
    result = evaluate_signal_dataset(
        _dataset(_signal(days[0]), _signal(days[1])),
        clock,
        evaluation_run_id="eval-3",
        config=EvaluationConfig(horizons=(1,)),
    )
    returns = sorted(row.forward_return for row in result.rows)
    assert returns == [Decimal("-0.250000"), Decimal("0.200000")]  # 9/12-1, 12/10-1

    summary = result.summary_for(1)
    assert summary is not None
    assert summary.sample_count == 2 and summary.excluded_count == 0
    assert summary.mean_return == Decimal("-0.025000")
    assert summary.median_return == Decimal("-0.025000")
    assert summary.win_rate == Decimal("0.500000")
    assert summary.min_return == Decimal("-0.250000")
    assert summary.max_return == Decimal("0.200000")
    assert summary.mean_ci_lower is None  # both events belong to one listing cluster
    assert summary.p10_return is not None
    assert summary.p90_return is not None


def test_evaluation_creates_no_account_objects() -> None:
    """Signal Evaluation must not smuggle in a portfolio: structural guard.

    Two assertions: the result object has no account vocabulary, and the module
    never imports execution or accounting semantics (it is research-only).
    """
    dual = build_dual_series_fixture()
    result = evaluate_signal_dataset(
        _dataset(_signal(date(2024, 1, 2))),
        dual.research_clock(),
        evaluation_run_id="eval-4",
        config=EvaluationConfig(horizons=(1,)),
        start_date=B0_START,
        end_date=B0_END,
    )
    for forbidden in (
        "final_cash",
        "final_equity",
        "orders",
        "fills",
        "positions",
        "initial_cash",
        "equity_curve",
        "ledger",
    ):
        assert not hasattr(result, forbidden), f"evaluation result exposes {forbidden}"

    source = pathlib.Path(evaluation_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    forbidden_modules = {
        "nooshare_core.backtest.execution.engine",
        "nooshare_core.backtest.execution.kernel",
        "nooshare_core.backtest.execution.execution",
        "nooshare_core.backtest.execution.lifecycle",
        "nooshare_core.backtest.accounting.accounting",
        "nooshare_core.backtest.accounting.costs",
        "nooshare_core.backtest.accounting.trades",
        "nooshare_core.backtest.domain.rules",
        "nooshare_core.backtest.historical_runtime.executor",
        "nooshare_core.backtest.historical_runtime.ledger",
        "nooshare_core.backtest.historical_runtime.kernel_execution",
    }
    assert not (imported & forbidden_modules), sorted(imported & forbidden_modules)


def test_evaluation_has_its_own_identity_and_scope() -> None:
    dual = build_dual_series_fixture()
    dataset = _dataset(
        _signal(date(2024, 1, 2)), _signal(date(2024, 1, 2), listing="other-listing")
    )
    result = evaluate_signal_dataset(
        dataset,
        dual.research_clock(),
        evaluation_run_id="eval-identity",
        config=EvaluationConfig(horizons=(1,)),
        universe=Universe.of([B0_LISTING]),
        start_date=B0_START,
        end_date=B0_END,
    )
    assert result.evaluation_run_id == "eval-identity"
    assert result.strategy_run_ref.strategy_run_id == SRUN
    assert result.strategy_run_ref.content_hash == dataset.content_hash()
    assert result.universe_size == 1
    # out-of-scope signals are not evaluated at all (no fabricated rows)
    assert {row.listing_id for row in result.rows} == {B0_LISTING}
    assert result.replayability == "LIMITED"


def test_evaluation_is_deterministic() -> None:
    dual = build_dual_series_fixture()
    dataset = _dataset(_signal(date(2024, 1, 2)), _signal(date(2024, 1, 5), SignalAction.EXIT))
    first = evaluate_signal_dataset(
        dataset,
        dual.research_clock(),
        evaluation_run_id="eval-det",
        config=EvaluationConfig(horizons=(1, 2)),
        start_date=B0_START,
        end_date=B0_END,
    )
    second = evaluate_signal_dataset(
        dataset,
        dual.research_clock(),
        evaluation_run_id="eval-det",
        config=EvaluationConfig(horizons=(1, 2)),
        start_date=B0_START,
        end_date=B0_END,
    )
    assert first.rows == second.rows
    assert first.to_dict() == second.to_dict()


def test_config_rejects_nonsense() -> None:
    with pytest.raises(ValueError):
        EvaluationConfig(horizons=())
    with pytest.raises(ValueError):
        EvaluationConfig(horizons=(0,))
    with pytest.raises(ValueError):
        EvaluationConfig(reference_basis="next_open")  # not implemented, not guessed


def test_listing_cluster_bootstrap_ci_and_quantiles_are_deterministic():
    signal_day = date(2024, 3, 1)
    rows = (
        SignalForwardReturn(
            signal_id="a1", listing_id="listing-a", signal_date=signal_day,
            signal_type="ENTRY", horizon_days=5, status=STATUS_OK,
            forward_return=Decimal("-0.100000"),
        ),
        SignalForwardReturn(
            signal_id="a2", listing_id="listing-a", signal_date=signal_day,
            signal_type="ENTRY", horizon_days=5, status=STATUS_OK,
            forward_return=Decimal("0.100000"),
        ),
        SignalForwardReturn(
            signal_id="b1", listing_id="listing-b", signal_date=signal_day,
            signal_type="ENTRY", horizon_days=5, status=STATUS_OK,
            forward_return=Decimal("0.200000"),
        ),
        SignalForwardReturn(
            signal_id="c1", listing_id="listing-c", signal_date=signal_day,
            signal_type="ENTRY", horizon_days=5, status=STATUS_OK,
            forward_return=Decimal("0.300000"),
        ),
    )
    first = _summarize_horizon(
        rows, 5, bootstrap_replicates=500, bootstrap_seed=17
    )
    second = _summarize_horizon(
        rows, 5, bootstrap_replicates=500, bootstrap_seed=17
    )

    assert first == second
    assert first.sample_count == 4
    assert first.mean_return == Decimal("0.125000")
    assert first.p10_return == Decimal("-0.040000")
    assert first.p25_return == Decimal("0.050000")
    assert first.p75_return == Decimal("0.225000")
    assert first.p90_return == Decimal("0.270000")
    assert first.bootstrap_cluster_count == 3
    assert first.bootstrap_replicates == 500
    assert first.mean_ci_lower is not None
    assert first.mean_ci_upper is not None
    assert first.mean_ci_lower <= first.mean_ci_upper


def test_evaluation_config_records_bootstrap_identity():
    config = EvaluationConfig(
        horizons=(1, 5),
        cluster_bootstrap_replicates=321,
        cluster_bootstrap_seed=9,
    )
    assert config.as_dict()["cluster_bootstrap_method"] == "listing_cluster_percentile"
    assert config.as_dict()["cluster_bootstrap_replicates"] == 321
    assert config.as_dict()["cluster_bootstrap_seed"] == 9
    with pytest.raises(ValueError, match="cluster_bootstrap_replicates"):
        EvaluationConfig(cluster_bootstrap_replicates=-1)


def test_cpo_event_evaluation_preserves_activity_and_candidate_denominators():
    dual = build_dual_series_fixture()
    evidence = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "change-point-onset",
        "arm": "E",
        "activity_triggers": [
            {
                "event_id": "activity-a",
                "event_type": "ACTIVITY_TRIGGER",
                "listing_id": B0_LISTING,
                "event_date": "2024-01-02",
                "status": "UNCONFIRMED_EXPIRED",
                "arm": "E",
            },
            {
                "event_id": "activity-outside",
                "event_type": "ACTIVITY_TRIGGER",
                "listing_id": "outside-universe",
                "event_date": "2024-01-02",
                "status": "PRICE_CONFIRMED",
                "arm": "E",
            },
        ],
        "candidate_events": [
            {
                "event_id": "candidate-not-selected",
                "event_type": "DETECTOR_CANDIDATE",
                "listing_id": B0_LISTING,
                "event_date": "2024-01-02",
                "status": "NOT_SELECTED_TOP_N",
                "selection_status": "NOT_SELECTED_TOP_N",
                "signal_emitted": False,
                "arm": "E",
            }
        ],
    }
    result = evaluate_strategy_event_evidence(
        strategy_run_id=SRUN,
        plugin_id="change-point-onset",
        plugin_version="0.1.0",
        event_evidence=evidence,
        strategy_input_fingerprints=[{"product": "cpo-feature-v1"}],
        research_clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        horizons=(1, 2, 5),
        bootstrap_replicates=50,
    )
    assert result["event_count"] == 3
    assert result["event_type_counts"] == {
        "ACTIVITY_TRIGGER": 2,
        "DETECTOR_CANDIDATE": 1,
    }
    assert len(result["source"]["event_evidence_sha256"]) == 64

    activity_h1 = next(
        item for item in result["horizon_summaries"]
        if item["event_type"] == "ACTIVITY_TRIGGER" and item["horizon_days"] == 1
    )
    assert activity_h1["event_count"] == 2
    assert activity_h1["sample_count"] == 1
    assert activity_h1["excluded_count"] == 1
    assert activity_h1["observation_status_counts"] == {
        "OK": 1,
        STATUS_OUT_OF_UNIVERSE: 1,
    }
    assert activity_h1["source_status_counts"] == {
        "PRICE_CONFIRMED": 1,
        "UNCONFIRMED_EXPIRED": 1,
    }
    assert activity_h1["mean_return"] == "0.100000"

    activity_h2 = next(
        item for item in result["horizon_summaries"]
        if item["event_type"] == "ACTIVITY_TRIGGER" and item["horizon_days"] == 2
    )
    assert activity_h2["event_count"] == 2
    assert activity_h2["sample_count"] == 0
    assert activity_h2["excluded_count"] == 2
    assert activity_h2["observation_status_counts"] == {
        "NO_BAR": 1,
        STATUS_OUT_OF_UNIVERSE: 1,
    }


def test_stage_event_ledger_expands_z_activity_and_price_confirmation_dates():
    evidence = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "zscore-activity-price",
        "arm": "ZAP",
        "events": [
            {
                "event_id": "chain-1",
                "event_type": "STAGE_CHAIN",
                "listing_id": B0_LISTING,
                "z_date": "2024-01-02",
                "activity_date": "2024-01-03",
                "price_confirmation_date": "2024-01-05",
                "terminal_status": "PRICE_CONFIRMED",
                "signal_emitted": True,
                "signal_date": "2024-01-05",
            },
            {
                "event_id": "chain-2",
                "event_type": "STAGE_CHAIN",
                "listing_id": B0_LISTING,
                "z_date": "2024-01-02",
                "activity_date": None,
                "price_confirmation_date": None,
                "terminal_status": "ACTIVITY_TIMEOUT",
                "signal_emitted": False,
            },
        ],
    }
    rows = normalize_strategy_event_rows("zscore-activity-price", evidence)
    assert [row["event_type"] for row in rows] == [
        "ACTIVITY_ONSET",
        "PRICE_CONFIRMATION",
        "Z_CANDIDATE",
        "Z_CANDIDATE",
    ]
    assert [row["event_date"] for row in rows] == [
        "2024-01-03",
        "2024-01-05",
        "2024-01-02",
        "2024-01-02",
    ]
    assert rows[-1]["source_status"] == "ACTIVITY_TIMEOUT"


def test_cpo_event_evaluation_rejects_unknown_evidence_schema_and_family():
    evidence = {
        "schema_version": "future-version",
        "strategy_family": "change-point-onset",
        "activity_triggers": [],
        "candidate_events": [],
    }
    with pytest.raises(ValueError, match="unsupported Strategy event evidence schema"):
        normalize_strategy_event_rows("change-point-onset", evidence)
    evidence["schema_version"] = "cpo-event-evidence-v1"
    with pytest.raises(ValueError, match="does not match"):
        normalize_strategy_event_rows("zscore-activity-price", evidence)


def test_cpo_events_outside_explicit_cohort_remain_in_denominator():
    dual = build_dual_series_fixture()
    evidence = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "change-point-onset",
        "arm": "E",
        "activity_triggers": [
            {
                "event_id": "before-window",
                "event_type": "ACTIVITY_TRIGGER",
                "listing_id": B0_LISTING,
                "event_date": "2023-12-29",
                "status": "UNCONFIRMED_EXPIRED",
            },
            {
                "event_id": "inside-window",
                "event_type": "ACTIVITY_TRIGGER",
                "listing_id": B0_LISTING,
                "event_date": "2024-01-03",
                "status": "PRICE_CONFIRMED",
            },
        ],
        "candidate_events": [],
    }
    result = evaluate_strategy_event_evidence(
        strategy_run_id=SRUN,
        plugin_id="change-point-onset",
        plugin_version="0.1.0",
        event_evidence=evidence,
        strategy_input_fingerprints=[],
        research_clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        horizons=(2,),
        cohort_start_date=date(2024, 1, 3),
        cohort_end_date=date(2024, 1, 5),
        bootstrap_replicates=0,
    )
    assert result["event_count"] == 2
    summary = result["horizon_summaries"][0]
    assert summary["event_count"] == 2
    assert summary["observation_status_counts"] == {
        "OK": 1,
        "OUT_OF_COHORT": 1,
    }
    assert summary["source_status_counts"] == {
        "PRICE_CONFIRMED": 1,
        "UNCONFIRMED_EXPIRED": 1,
    }
