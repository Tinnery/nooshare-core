"""Hand-computable tests for change-point onset ablation arms."""

from __future__ import annotations

from dataclasses import fields

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, TradingCalendar
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.models import Bar, SignalAction
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.infrastructure.feature_reader import FeatureRequestSet, FeatureSlice, FeatureSliceSet
from nooshare_core.strategy.theses.change_point_onset.params import ChangePointOnsetParams
from nooshare_core.strategy.theses.change_point_onset.plugin import (
    ChangePointOnsetThesis,
    _percentile_ranks,
)
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.thesis import params_sha256
# Imported after the thesis modules: importing the writer first changes the
# package initialisation order and trips the existing catalog/plugin cycle.
from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    SignalValidationError,
    StrategyRunRecord,
    validate_signals,
)

L1, L2 = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))


def _weekdays(count: int, start: date = date(2024, 1, 2)) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _context(
    day: date,
    listings: tuple[str, ...],
    days: list[date],
    amounts: dict[str, float | None],
    returns: dict[str, float | None],
    missing_bars: set[tuple[str, date]] | None = None,
    amount_statuses: dict[str, str] | None = None,
    return_statuses: dict[str, str] | None = None,
    baseline_values: dict[str, float | None] | None = None,
) -> ThesisContext:
    missing = missing_bars or set()
    bars = [
        Bar(
            listing_id=listing,
            trade_date=bar_day,
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("9"),
            close=Decimal("10"),
            volume=1000,
        )
        for listing in listings
        for bar_day in days
        if (listing, bar_day) not in missing
    ]
    calendar = TradingCalendar(trading_days=days)
    store = DailyBarStore(bars=bars)
    market = CrossSectionContext(
        as_of_date=day,
        universe=Universe.of(listings),
        _bar_store=store,
        calendar=calendar,
    )
    slices = (
        FeatureSlice(
            trade_date=day,
            column="turnover_log_robust_z",
            values={
                listing: Decimal(str(value))
                for listing, value in amounts.items()
                if value is not None
            },
            statuses=amount_statuses or {},
            observed_listings=frozenset(
                set(amounts) | set(amount_statuses or {})
            ),
        ),
        FeatureSlice(
            trade_date=day,
            column="residual_return_robust_z",
            values={
                listing: Decimal(str(value))
                for listing, value in returns.items()
                if value is not None
            },
            statuses=return_statuses or {},
            observed_listings=frozenset(
                set(returns) | set(return_statuses or {})
            ),
        ),
        FeatureSlice(
            trade_date=day,
            column="close_zscore",
            values={
                listing: Decimal(str(value))
                for listing, value in (
                    baseline_values
                    if baseline_values is not None
                    else {item: 3.0 for item in listings}
                ).items()
                if value is not None
            },
        ),
    )
    return ThesisContext(
        market=market,
        features=FeatureSliceSet(trade_date=day, slices=slices),
    )


def _drive(
    thesis: ChangePointOnsetThesis,
    listings: tuple[str, ...],
    days: list[date],
    amount_rows: list[dict[str, float | None]],
    return_rows: list[dict[str, float | None]],
) -> dict[date, object]:
    result = {}
    for index, day in enumerate(days):
        result[day] = thesis.generate_decision(
            _context(
                day,
                listings,
                days,
                amount_rows[index],
                return_rows[index],
            )
        )
    return result


def test_percentile_ranks_use_average_ties_and_stable_values():
    result = _percentile_ranks({"a": 3.0, "b": 2.0, "c": 2.0, "d": 1.0})
    assert result["a"] == 1.0
    assert result["b"] == result["c"] == 0.5
    assert result["d"] == 0.0


def test_params_declare_only_the_features_needed_by_each_ablation():
    expected = {
        "A": ("close_zscore",),
        "B": ("residual_return_robust_z",),
        "C": ("turnover_log_robust_z",),
        "D": ("residual_return_robust_z",),
        "E": ("turnover_log_robust_z", "residual_return_robust_z"),
        "F": ("residual_return_robust_z",),
        "G": ("turnover_log_robust_z", "residual_return_robust_z"),
        "H": ("turnover_log_robust_z", "residual_return_robust_z"),
    }
    for arm, columns in expected.items():
        params = ChangePointOnsetParams(ablation=arm)  # type: ignore[arg-type]
        assert params.columns == columns


def test_cusum_return_arm_emits_a_single_positive_event():
    days = _weekdays(6)
    thesis = ChangePointOnsetThesis(
        "run-b",
        ChangePointOnsetParams(ablation="B", cooldown_days=20),
    )
    returns = [
        {L1: 2.0, L2: 0.0},
        {L1: 2.0, L2: 0.0},
        {L1: 2.0, L2: 0.0},
        {L1: 2.0, L2: 0.0},
        {L1: 0.0, L2: 0.0},
        {L1: 0.0, L2: 0.0},
    ]
    amounts = [{} for _ in days]
    results = _drive(thesis, (L1, L2), days, amounts, returns)
    events = [
        signal
        for batch in results.values()
        for signal in batch.signals
    ]
    assert len(events) == 1
    assert events[0].listing_id == L1
    assert events[0].signal_date == days[3]
    assert events[0].action == SignalAction.ENTRY
    assert events[0].reason.startswith("change_point_onset:B:cusum_return")


def test_activity_only_arm_does_not_require_a_positive_price_response():
    days = _weekdays(5)
    thesis = ChangePointOnsetThesis(
        "run-c",
        ChangePointOnsetParams(ablation="C", cooldown_days=20),
    )
    amounts = [
        {L1: 2.0, L2: 0.0},
        {L1: 2.0, L2: 0.0},
        {L1: 2.0, L2: 0.0},
        {L1: 2.0, L2: 0.0},
        {L1: 0.0, L2: 0.0},
    ]
    # No positive return input is declared or required by arm C.
    results = _drive(thesis, (L1, L2), days, amounts, [{} for _ in days])
    events = [signal for batch in results.values() for signal in batch.signals]
    assert len(events) == 1
    assert events[0].listing_id == L1
    assert "activity_only" in events[0].reason


def test_activity_lead_is_recorded_before_later_price_confirmation():
    days = _weekdays(10)
    thesis = ChangePointOnsetThesis(
        "run-e",
        ChangePointOnsetParams(
            ablation="E",
            confirmation_window_days=10,
            cooldown_days=20,
        ),
    )
    amounts = [
        {L1: value, L2: 0.0}
        for value in (2.0, 2.0, 2.0, 2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    ]
    returns = [
        {L1: value, L2: 0.0}
        for value in (0.0, 0.0, 0.0, 0.0, 2.0, 2.0, 2.0, 2.0, 0.0, 0.0)
    ]
    results = _drive(thesis, (L1, L2), days, amounts, returns)
    events = [signal for batch in results.values() for signal in batch.signals]
    assert len(events) == 1
    assert events[0].listing_id == L1
    assert events[0].signal_date == days[7]
    assert "path=activity_lead" in events[0].reason
    # Activity alarm on days[3], price confirmation on days[7]: four trading days.
    assert "activity_lag=4:" in events[0].reason
    snapshot = thesis.state_snapshot()
    assert snapshot["activity_trigger_count"] == 1
    assert snapshot["activity_confirmation_count"] == 1


def test_topn_arms_publish_ranked_selection_snapshots():
    days = _weekdays(5)
    thesis = ChangePointOnsetThesis(
        "run-d",
        ChangePointOnsetParams(ablation="D", top_n=1, cooldown_days=20),
    )
    returns = [
        {L1: 2.0, L2: 1.0},
        {L1: 2.0, L2: 1.0},
        {L1: 2.0, L2: 1.0},
        {L1: 2.0, L2: 1.0},
        {L1: 0.0, L2: 0.0},
    ]
    results = _drive(
        thesis, (L1, L2), days, [{} for _ in days], returns
    )
    last_selection = results[days[3]].selections
    assert len(last_selection) == 1
    assert last_selection[0].listing_id == L1
    assert last_selection[0].rank == 1
    assert results[days[3]].signals[0].listing_id == L1


def test_detector_state_is_explicit_and_deterministic():
    days = _weekdays(4)
    params = ChangePointOnsetParams(ablation="B")
    first = ChangePointOnsetThesis("run-1", params)
    second = ChangePointOnsetThesis("run-2", params)
    amounts = [{} for _ in days]
    returns = [{L1: 2.0, L2: 0.0} for _ in days]
    _drive(first, (L1, L2), days, amounts, returns)
    _drive(second, (L1, L2), days, amounts, returns)
    state_a = first.state_snapshot()
    state_b = second.state_snapshot()
    assert state_a["detector_state_sha256"] == state_b["detector_state_sha256"]
    assert state_a["restorable"] is False
    assert state_a["decision_days"] == len(days)


def test_arm_a_uses_the_frozen_close_zscore_topn_feature_as_baseline():
    days = _weekdays(3)
    thesis = ChangePointOnsetThesis(
        "run-a",
        ChangePointOnsetParams(ablation="A", top_n=1, cooldown_days=20),
    )
    results = _drive(
        thesis,
        (L1, L2),
        days,
        [{} for _ in days],
        [{} for _ in days],
    )
    first = results[days[0]]
    assert len(first.selections) == 1
    assert first.selections[0].listing_id == L1
    assert len(first.signals) == 1
    assert first.signals[0].action == SignalAction.ENTRY
    assert first.signals[0].reason.startswith(
        "change_point_onset:A:frozen_close_zscore_topn_baseline"
    )


def test_arm_a_declares_the_frozen_zscore_product_and_period():
    from nooshare_core.backtest.historical_runtime.universe import Universe

    params = ChangePointOnsetParams(ablation="A", baseline_period=20)
    request_set = params.feature_request_set(
        Universe.of([L1, L2]), date(2024, 1, 2), date(2024, 1, 10)
    )
    assert isinstance(request_set, FeatureRequestSet)
    assert len(request_set.requests) == 1
    request = request_set.requests[0]
    assert request.product == "indicators.listing_zscore"
    assert request.column == "close_zscore"
    assert request.period == 20


def test_rank_then_detect_does_not_accumulate_detector_state_outside_prefilter():
    days = _weekdays(4)
    detect_then_rank = ChangePointOnsetThesis(
        "run-detect-first",
        ChangePointOnsetParams(
            ablation="D",
            top_n=1,
            cooldown_days=20,
            candidate_order="detect_then_rank",
        ),
    )
    rank_then_detect = ChangePointOnsetThesis(
        "run-rank-first",
        ChangePointOnsetParams(
            ablation="D",
            top_n=1,
            cooldown_days=20,
            candidate_order="rank_then_detect",
        ),
    )
    amounts = [{} for _ in days]
    returns = [
        {L1: 2.0, L2: 3.0},
        {L1: 2.0, L2: 3.0},
        {L1: 2.0, L2: 3.0},
        {L1: 2.0, L2: 0.0},
    ]
    detect_batches = _drive(
        detect_then_rank, (L1, L2), days, amounts, returns
    )
    rank_batches = _drive(
        rank_then_detect, (L1, L2), days, amounts, returns
    )

    # On the fourth day L1 enters the prefilter Top-N. Detect-first has carried
    # its three prior innovations and crosses h; rank-first reset L1's state on
    # the three out-of-pool days, so a single observation cannot trigger it.
    assert detect_batches[days[3]].signals[0].listing_id == L1
    assert rank_batches[days[3]].selections[0].listing_id == L1
    assert all(signal.listing_id != L1 for signal in rank_batches[days[3]].signals)
    state = rank_then_detect.state_snapshot()
    assert state["listing_count"] == 2


def test_rank_then_detect_is_rejected_for_arms_without_topn():
    with pytest.raises(ValueError, match="requires an ablation with Top-N"):
        ChangePointOnsetParams(
            ablation="B",
            candidate_order="rank_then_detect",
        )


def test_thesis_state_counts_explicit_feature_missing_reasons():
    day = _weekdays(1)[0]
    thesis = ChangePointOnsetThesis(
        "run-status",
        ChangePointOnsetParams(ablation="E"),
    )
    context = _context(
        day,
        (L1, L2),
        [day],
        {L1: None, L2: 1.0},
        {L1: None, L2: 1.0},
        amount_statuses={L1: "WARMUP", L2: "VALID"},
        return_statuses={L1: "BETA_WARMUP", L2: "VALID"},
    )
    thesis.generate_decision(context)
    state = thesis.state_snapshot()
    assert state["feature_status_counts"] == {
        "residual_return_robust_z": {"BETA_WARMUP": 1, "VALID": 1},
        "turnover_log_robust_z": {"VALID": 1, "WARMUP": 1},
    }


def test_detector_state_digest_changes_when_only_bocpd_internal_parameters_change():
    days = _weekdays(4)
    params = ChangePointOnsetParams(ablation="F")
    first = ChangePointOnsetThesis("run-full-state-a", params)
    second = ChangePointOnsetThesis("run-full-state-b", params)
    amounts = [{} for _ in days]
    returns = [{L1: 0.1, L2: -0.1} for _ in days]
    _drive(first, (L1, L2), days, amounts, returns)
    _drive(second, (L1, L2), days, amounts, returns)

    before = first.state_snapshot()
    second_tracker = second._states[L1].return_bocpd
    first_tracker = first._states[L1].return_bocpd
    assert second_tracker is not None and second_tracker.means is not None
    assert first_tracker is not None and first_tracker.means is not None

    # Keep posterior size, argmax, and change probability unchanged while
    # perturbing a sufficient statistic: the digest must still detect it.
    second_tracker.means[0] += 0.001
    after = second.state_snapshot()
    assert before["detector_state_sha256"] != after["detector_state_sha256"]


def test_a0_verification_window_requires_persistence_and_breaks_on_missing():
    days = _weekdays(4)
    listings = (L1,)
    baseline = [
        {L1: 3.0},  # single-day spike only
        {L1: None},  # traded day with a missing published feature
        {L1: 3.0},
        {L1: 3.0},
    ]
    plain = _drive(
        ChangePointOnsetThesis("run-a", ChangePointOnsetParams(ablation="A", cooldown_days=50)),
        listings,
        days,
        [{} for _ in days],
        [{} for _ in days],
    )
    assert [signal.signal_date for batch in plain.values() for signal in batch.signals] == [
        days[0]
    ]
    results = {}
    thesis = ChangePointOnsetThesis(
        "run-a0",
        ChangePointOnsetParams(
            ablation="A", verification_window_days=2, cooldown_days=50
        ),
    )
    for index, day in enumerate(days):
        results[day] = thesis.generate_decision(
            _context(
                day,
                listings,
                days,
                {},
                {},
                baseline_values=baseline[index],
            )
        )
    assert [signal.signal_date for batch in results.values() for signal in batch.signals] == [
        days[3]
    ]


def test_candidate_cap_limits_uncapped_arms_without_changing_arm_definitions():
    days = _weekdays(4)
    listings = (L1, L2)
    amounts = [{listing: 2.0 for listing in listings} for _ in days]
    uncapped = _drive(
        ChangePointOnsetThesis("run-c", ChangePointOnsetParams(ablation="C", cooldown_days=20)),
        listings,
        days,
        amounts,
        [{} for _ in days],
    )
    capped_thesis = ChangePointOnsetThesis(
        "run-c-cap",
        ChangePointOnsetParams(ablation="C", cooldown_days=20, candidate_cap=1),
    )
    capped = _drive(
        capped_thesis,
        listings,
        days,
        amounts,
        [{} for _ in days],
    )
    assert sum(len(batch.signals) for batch in uncapped.values()) == 2
    capped_events = [signal for batch in capped.values() for signal in batch.signals]
    assert [signal.listing_id for signal in capped_events] == [L1]
    evidence = capped_thesis.state_snapshot()["event_evidence"]
    candidates = evidence["candidate_events"]
    assert len(candidates) == 2
    assert {item["status"] for item in candidates} == {
        "EMITTED",
        "NOT_SELECTED_CANDIDATE_CAP",
    }
    assert {item["selection_status"] for item in candidates} == {
        "SELECTED",
        "NOT_SELECTED_CANDIDATE_CAP",
    }


def test_candidate_cap_is_rejected_for_topn_arms():
    with pytest.raises(ValueError):
        ChangePointOnsetParams(ablation="D", candidate_cap=10)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ChangePointOnsetParams(ablation="E", verification_window_days=3)  # type: ignore[arg-type]


def test_unconfirmed_activity_trigger_is_counted_but_not_emitted():
    days = _weekdays(6)
    thesis = ChangePointOnsetThesis(
        "run-e-unconfirmed",
        ChangePointOnsetParams(ablation="E", cooldown_days=20),
    )
    amounts = [{L1: 2.0, L2: 0.0} for _ in days]
    results = _drive(thesis, (L1, L2), days, amounts, [{} for _ in days])
    assert [signal for batch in results.values() for signal in batch.signals] == []
    snapshot = thesis.state_snapshot()
    assert snapshot["activity_trigger_count"] == 1
    assert snapshot["activity_confirmation_count"] == 0


def _publish_record(run_id: str, days: list[date]) -> StrategyRunRecord:
    universe = Universe.of([L1, L2])
    return StrategyRunRecord(
        strategy_run_id=run_id,
        plugin_id="change-point-onset",
        plugin_version="0.1.0",
        strategy_repo_commit_hash="a" * 40,
        plugin_artifact_sha256="b" * 64,
        contract_version="2",
        identity_verification="UNVERIFIED",
        params={"ablation": "B"},
        param_schema_version="1",
        universe_listing_ids=universe.listing_ids,
        universe_content_hash=universe.content_hash(),
        start_date=days[0],
        end_date=days[-1],
    )


def test_uncapped_arm_entries_are_publishable_with_their_target_set():
    """Regression for the full-market B/C publication failure (75,428 problems).

    An uncapped detector arm's selected candidates are the day's target set; the
    writer accepts an ENTRY only for a name in that set. Before this snapshot was
    published, every B / C / *_cap10 run was refused at publication time.
    """
    days = _weekdays(6)
    thesis = ChangePointOnsetThesis(
        "run-b-publish",
        ChangePointOnsetParams(ablation="B", cooldown_days=20),
    )
    returns = [{L1: 2.0, L2: 0.0}] * 4 + [{L1: 0.0, L2: 0.0}] * 2
    results = _drive(thesis, (L1, L2), days, [{} for _ in days], returns)
    signals = [signal for batch in results.values() for signal in batch.signals]
    assert len(signals) == 1
    selections = [selection for batch in results.values() for selection in batch.selections]
    assert selections, "an uncapped arm must publish its target set"
    alarm_day = signals[0].signal_date
    day_selections = results[alarm_day].selections
    assert [selection.rank for selection in day_selections] == list(
        range(1, len(day_selections) + 1)
    )
    assert {selection.listing_id for selection in day_selections} >= {
        signal.listing_id for signal in signals
    }
    record = _publish_record("run-b-publish", days)
    ordered = validate_signals(signals, record, selections=selections, decision_days=days)
    assert len(ordered) == 1
    # The pre-fix shape (no selection snapshot) is refused, not repaired.
    with pytest.raises(SignalValidationError, match="target set"):
        validate_signals(signals, record, selections=(), decision_days=days)


def test_activity_only_arm_entries_are_publishable_with_their_target_set():
    days = _weekdays(5)
    thesis = ChangePointOnsetThesis(
        "run-c-publish",
        ChangePointOnsetParams(ablation="C", cooldown_days=20),
    )
    amounts = [{L1: 2.0, L2: 2.0}] * 4 + [{L1: 0.0, L2: 0.0}]
    results = _drive(thesis, (L1, L2), days, amounts, [{} for _ in days])
    signals = [signal for batch in results.values() for signal in batch.signals]
    assert len(signals) == 2
    selections = [selection for batch in results.values() for selection in batch.selections]
    record = _publish_record("run-c-publish", days)
    assert len(validate_signals(signals, record, selections=selections, decision_days=days)) == 2
    with pytest.raises(SignalValidationError, match="target set"):
        validate_signals(signals, record, selections=(), decision_days=days)

def test_change_point_params_canonical_covers_every_declared_field():
    params = ChangePointOnsetParams()
    declared_fields = {item.name for item in fields(params)}

    # Derived keys such as baseline_feature may also be present, but no
    # dataclass parameter may be omitted from the persisted identity.
    assert declared_fields <= set(params.canonical())


def test_parameter_hash_changes_when_a0_or_cap10_controls_change():
    comparisons = (
        (
            ChangePointOnsetParams(ablation="A"),
            ChangePointOnsetParams(ablation="A", verification_window_days=7),
            "verification_window_days",
        ),
        (
            ChangePointOnsetParams(ablation="B"),
            ChangePointOnsetParams(ablation="B", candidate_cap=10),
            "candidate_cap",
        ),
        (
            ChangePointOnsetParams(ablation="C"),
            ChangePointOnsetParams(ablation="C", candidate_cap=10),
            "candidate_cap",
        ),
    )
    for baseline, controlled, field_name in comparisons:
        baseline_params = baseline.canonical()
        controlled_params = controlled.canonical()
        assert field_name in baseline_params
        assert field_name in controlled_params
        assert baseline_params[field_name] != controlled_params[field_name]
        assert params_sha256(baseline_params) != params_sha256(controlled_params)



def test_event_evidence_preserves_unconfirmed_activity_trigger_denominator():
    days = _weekdays(10)
    thesis = ChangePointOnsetThesis(
        "run-event-evidence",
        ChangePointOnsetParams(
            ablation="E",
            confirmation_window_days=2,
            cooldown_days=20,
        ),
    )
    amounts = [
        {L1: value, L2: 0.0}
        for value in (2.0, 2.0, 2.0, 2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    ]
    results = _drive(thesis, (L1, L2), days, amounts, [{} for _ in days])
    assert not [signal for batch in results.values() for signal in batch.signals]
    evidence = thesis.state_snapshot()["event_evidence"]
    assert evidence["schema_version"] == "cpo-event-evidence-v1"
    assert len(evidence["activity_triggers"]) == 1
    trigger = evidence["activity_triggers"][0]
    assert trigger["listing_id"] == L1
    assert trigger["event_date"] == days[3].isoformat()
    assert trigger["status"] == "UNCONFIRMED_EXPIRED"
    assert evidence["candidate_events"] == []
