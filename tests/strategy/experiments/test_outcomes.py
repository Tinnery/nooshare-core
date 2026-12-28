"""Tests for causal, right-censor-aware first-passage outcome labels."""

from __future__ import annotations

import pytest

from nooshare_core.strategy.experiments.outcomes import (
    first_passage_competing_risk,
)


def test_first_passage_labels_first_upside_crossing_and_stops():
    result = first_passage_competing_risk(
        [0.005, 0.02, -0.5, 0.5],
        pre_event_daily_volatility=0.01,
        barrier_sigma=1.5,
        horizon=4,
    )

    assert result.outcomes == (0, 1)
    assert result.event_time == 2
    assert result.cause == "upside"
    assert result.mature is True
    assert result.censored is False


def test_first_passage_labels_downside_crossing():
    result = first_passage_competing_risk(
        [-0.02, 0.4],
        pre_event_daily_volatility=0.01,
        barrier_sigma=1.5,
        horizon=2,
    )

    assert result.outcomes == (2,)
    assert result.event_time == 1
    assert result.cause == "downside"
    assert result.mature is True


def test_first_passage_full_horizon_without_crossing_is_event_free():
    result = first_passage_competing_risk(
        [0.001] * 5,
        pre_event_daily_volatility=0.01,
        barrier_sigma=2.0,
        horizon=5,
    )

    assert result.outcomes == (0, 0, 0, 0, 0)
    assert result.event_time is None
    assert result.cause is None
    assert result.mature is True
    assert result.censored is False


def test_first_passage_missing_interval_right_censors_without_forward_fill():
    result = first_passage_competing_risk(
        [0.001, None, 0.5, -0.5],
        pre_event_daily_volatility=0.01,
        barrier_sigma=1.5,
        horizon=4,
    )

    assert result.outcomes == (0,)
    assert result.event_time is None
    assert result.cause is None
    assert result.observed_intervals == 1
    assert result.mature is False
    assert result.censored is True


def test_first_passage_short_history_is_not_mislabelled_event_free():
    result = first_passage_competing_risk(
        [0.001, 0.001],
        pre_event_daily_volatility=0.01,
        barrier_sigma=2.0,
        horizon=5,
    )

    assert result.outcomes == (0, 0)
    assert result.mature is False
    assert result.censored is True


def test_first_passage_rejects_invalid_scale_horizon_and_value_type():
    with pytest.raises(ValueError, match="pre_event_daily_volatility"):
        first_passage_competing_risk(
            [0.0], pre_event_daily_volatility=0.0, barrier_sigma=2.0, horizon=1
        )
    with pytest.raises(ValueError, match="barrier_sigma"):
        first_passage_competing_risk(
            [0.0], pre_event_daily_volatility=0.01, barrier_sigma=0.0, horizon=1
        )
    with pytest.raises(ValueError, match="horizon"):
        first_passage_competing_risk(
            [0.0], pre_event_daily_volatility=0.01, barrier_sigma=2.0, horizon=0
        )
    with pytest.raises(TypeError, match="real number or None"):
        first_passage_competing_risk(
            ["0.0"],  # type: ignore[list-item]
            pre_event_daily_volatility=0.01,
            barrier_sigma=2.0,
            horizon=1,
        )
