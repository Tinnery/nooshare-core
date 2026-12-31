from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isclose

import pytest

from nooshare_core.backtest.historical_runtime.signal_quality import (
    evaluate_cross_sectional_signal_quality,
)


@dataclass(frozen=True)
class _Signal:
    listing_id: str
    signal_date: date
    action: str
    score: float | None


@dataclass(frozen=True)
class _Dataset:
    strategy_run_id: str
    signals: tuple[_Signal, ...]


@dataclass(frozen=True)
class _ForwardReturn:
    signal_id: str
    listing_id: str
    signal_date: date
    signal_type: str
    horizon_days: int
    status: str
    forward_return: float | None


def _make_inputs(
    scores: list[float | None],
    returns: list[float | None],
    *,
    actions: list[str] | None = None,
    statuses: list[str] | None = None,
    horizon: int = 5,
) -> tuple[_Dataset, list[_ForwardReturn]]:
    strategy_run_id = "srun-quality-test"
    signal_date = date(2024, 1, 2)
    action_values = actions or ["ENTRY"] * len(scores)
    status_values = statuses or ["OK"] * len(scores)
    signals = tuple(
        _Signal(f"listing-{i:03d}", signal_date, action_values[i], scores[i])
        for i in range(len(scores))
    )
    rows = [
        _ForwardReturn(
            signal_id=f"{strategy_run_id}:{i:06d}",
            listing_id=signal.listing_id,
            signal_date=signal.signal_date,
            signal_type=signal.action,
            horizon_days=horizon,
            status=status_values[i],
            forward_return=returns[i],
        )
        for i, signal in enumerate(signals)
    ]
    return _Dataset(strategy_run_id, signals), rows


def test_monotonic_scores_produce_positive_rank_ic_and_top_bottom_spread() -> None:
    scores = [float(i) for i in range(1, 11)]
    returns = [score / 100.0 for score in scores]
    dataset, rows = _make_inputs(scores, returns)

    report = evaluate_cross_sectional_signal_quality(
        dataset, rows, min_cross_section=5, quantile=0.2
    )
    summary = report.summary_for(5)

    assert summary is not None
    assert summary.rank_ic_day_count == 1
    assert isclose(summary.mean_daily_rank_ic or 0.0, 1.0)
    assert (summary.mean_top_bottom_spread or 0.0) > 0.0
    assert (summary.mean_top_quantile_return or 0.0) > (
        summary.mean_bottom_quantile_return or 0.0
    )


def test_inverse_scores_produce_negative_rank_ic_and_spread() -> None:
    scores = [float(i) for i in range(1, 11)]
    returns = [-score / 100.0 for score in scores]
    dataset, rows = _make_inputs(scores, returns)

    summary = evaluate_cross_sectional_signal_quality(
        dataset, rows, min_cross_section=5
    ).summary_for(5)

    assert summary is not None
    assert isclose(summary.mean_daily_rank_ic or 0.0, -1.0)
    assert (summary.positive_rank_ic_rate or 0.0) == 0.0
    assert (summary.mean_top_bottom_spread or 0.0) < 0.0


def test_constant_scores_do_not_create_artificial_rank_information() -> None:
    dataset, rows = _make_inputs([2.0] * 8, [i / 100.0 for i in range(8)])

    summary = evaluate_cross_sectional_signal_quality(
        dataset, rows, min_cross_section=5
    ).summary_for(5)

    assert summary is not None
    assert summary.rank_ic_day_count == 0
    assert summary.mean_daily_rank_ic is None
    assert summary.mean_top_bottom_spread is None


def test_entry_filter_exclusions_and_missing_scores_are_counted() -> None:
    scores = [1.0, 2.0, 3.0, None, 5.0, 6.0, 7.0]
    returns = [0.01, 0.02, 0.03, 0.04, None, 0.06, 0.07]
    actions = ["ENTRY", "ENTRY", "ENTRY", "ENTRY", "ENTRY", "EXIT", "ENTRY"]
    statuses = ["OK", "OK", "OK", "OK", "NO_BAR", "OK", "OK"]
    dataset, rows = _make_inputs(
        scores, returns, actions=actions, statuses=statuses
    )

    summary = evaluate_cross_sectional_signal_quality(
        dataset, rows, min_cross_section=3
    ).summary_for(5)

    assert summary is not None
    # EXIT is not part of the default ENTRY analysis.
    assert summary.candidate_count == 6
    assert summary.no_score_count == 1
    assert summary.no_observation_count == 1
    assert summary.scored_pair_count == 4


def test_identity_mismatch_is_rejected_before_metrics_are_returned() -> None:
    dataset, rows = _make_inputs([1.0, 2.0, 3.0], [0.01, 0.02, 0.03])
    bad = rows[0]
    rows[0] = _ForwardReturn(
        signal_id=bad.signal_id,
        listing_id="another-listing",
        signal_date=bad.signal_date,
        signal_type=bad.signal_type,
        horizon_days=bad.horizon_days,
        status=bad.status,
        forward_return=bad.forward_return,
    )

    with pytest.raises(ValueError, match="identity mismatch"):
        evaluate_cross_sectional_signal_quality(dataset, rows, min_cross_section=3)


def test_too_small_cross_sections_are_not_reported_as_evidence() -> None:
    dataset, rows = _make_inputs([1.0, 2.0, 3.0, 4.0], [0.01, 0.02, 0.03, 0.04])

    summary = evaluate_cross_sectional_signal_quality(
        dataset, rows, min_cross_section=5
    ).summary_for(5)

    assert summary is not None
    assert summary.scored_pair_count == 4
    assert summary.eligible_day_count == 0
    assert summary.excluded_small_cross_section_day_count == 1
    assert summary.rank_ic_day_count == 0



def test_duplicate_listing_in_same_date_and_horizon_is_rejected() -> None:
    dataset, rows = _make_inputs(
        [1.0, 2.0, 3.0, 4.0, 5.0],
        [0.01, 0.02, 0.03, 0.04, 0.05],
    )
    duplicate = rows[0]
    rows.append(
        _ForwardReturn(
            signal_id=duplicate.signal_id,
            listing_id=duplicate.listing_id,
            signal_date=duplicate.signal_date,
            signal_type=duplicate.signal_type,
            horizon_days=duplicate.horizon_days,
            status="NO_BAR",
            forward_return=None,
        )
    )

    with pytest.raises(ValueError, match="duplicate listing"):
        evaluate_cross_sectional_signal_quality(dataset, rows, min_cross_section=3)

@pytest.mark.parametrize(
    ("sample_count", "expected_per_tail"),
    [(6, 1), (10, 2), (11, 2)],
)
def test_top_bottom_quantiles_are_symmetric_for_non_multiple_sample_sizes(
    sample_count: int,
    expected_per_tail: int,
) -> None:
    scores = [float(index) for index in range(sample_count)]
    returns = [float(index) / 100.0 for index in range(sample_count)]
    dataset, rows = _make_inputs(scores, returns)

    summary = evaluate_cross_sectional_signal_quality(
        dataset, rows, min_cross_section=5, quantile=0.2
    ).summary_for(5)

    assert summary is not None
    expected_bottom = sum(returns[:expected_per_tail]) / expected_per_tail
    expected_top = sum(returns[-expected_per_tail:]) / expected_per_tail
    assert isclose(summary.mean_bottom_quantile_return or 0.0, expected_bottom)
    assert isclose(summary.mean_top_quantile_return or 0.0, expected_top)
