"""Independent tests for the pure sequential change-point algorithms."""

from __future__ import annotations

import math

import pytest

from nooshare_core.strategy.experiments.change_point import (
    BocpdTracker,
    CusumTracker,
    bocpd_detect,
    cusum_detect,
)


def test_cusum_does_not_alarm_on_a_flat_zero_innovation_stream():
    result = cusum_detect([0.0] * 100)

    assert result.events == ()
    assert all(point.positive_statistic == 0.0 for point in result.points)
    assert all(point.negative_statistic == 0.0 for point in result.points)


def test_cusum_detects_positive_and_negative_mean_shifts_separately():
    positive = cusum_detect([0.0] * 10 + [1.5] * 8)
    negative = cusum_detect([0.0] * 10 + [-1.5] * 8)

    assert positive.events
    assert positive.events[0].direction == "positive"
    assert positive.events[0].index == 14
    assert negative.events
    assert negative.events[0].direction == "negative"
    assert negative.events[0].index == 14


def test_cusum_missing_policy_reset_and_skip_are_distinct():
    values = [1.5, 1.5, None, 1.5, 1.5]

    reset = cusum_detect(
        values, allowance=0.5, threshold=3.0, missing_policy="reset"
    )
    skipped = cusum_detect(
        values, allowance=0.5, threshold=3.0, missing_policy="skip"
    )

    assert reset.events == ()
    assert skipped.events[0].index == 3
    assert skipped.points[2].value is None


def test_cusum_does_not_mutate_input_and_rejects_bad_parameters():
    values = [0.0, 1.0, 2.0]
    snapshot = list(values)

    cusum_detect(values)

    assert values == snapshot
    with pytest.raises(ValueError, match="threshold"):
        cusum_detect(values, threshold=0.0)
    with pytest.raises(ValueError, match="allowance"):
        cusum_detect(values, allowance=-0.1)
    with pytest.raises(TypeError, match="real number or None"):
        cusum_detect([0.0, "1.0"])  # type: ignore[list-item]


def test_bocpd_probabilities_are_finite_bounded_and_prefix_causal():
    values = [0.0] * 40 + [4.0, 4.0, 4.0, 4.0]
    complete = bocpd_detect(values, hazard=0.01, max_run_length=20)
    prefix = bocpd_detect(values[:40], hazard=0.01, max_run_length=20)

    assert complete.points[0].change_probability is None
    for point in complete.points:
        if point.change_probability is not None:
            assert math.isfinite(point.change_probability)
            assert 0.0 <= point.change_probability <= 1.0
            assert point.most_likely_run_length is not None
            assert 0 <= point.most_likely_run_length <= 20

    assert complete.points[:40] == prefix.points
    pre_change = [
        point.change_probability
        for point in complete.points[10:40]
        if point.change_probability is not None
    ]
    first_shift_probability = complete.points[40].change_probability
    assert first_shift_probability is not None
    assert first_shift_probability > max(pre_change)
    assert complete.alarms(0.5)[0].index == 40


def test_bocpd_missing_reset_starts_a_new_sequence_without_fake_alarm():
    result = bocpd_detect(
        [0.0, 0.0, 0.0, None, 3.0, 3.0],
        hazard=0.01,
        max_run_length=8,
        missing_policy="reset",
    )

    assert result.points[3].change_probability is None
    assert result.points[4].change_probability is None
    assert result.points[4].most_likely_run_length == 0
    assert result.points[5].change_probability is not None


def test_bocpd_skip_does_not_reset_the_posterior():
    result = bocpd_detect(
        [0.0, 0.0, None, 0.0],
        hazard=0.01,
        max_run_length=8,
        missing_policy="skip",
    )

    assert result.points[2].change_probability is None
    assert result.points[3].most_likely_run_length == 2


def test_bocpd_rejects_invalid_hazard_run_length_and_alarm_threshold():
    result = bocpd_detect([0.0, 1.0], hazard=0.01)
    with pytest.raises(ValueError, match="hazard"):
        bocpd_detect([0.0, 1.0], hazard=1.0)
    with pytest.raises(ValueError, match="max_run_length"):
        bocpd_detect([0.0, 1.0], max_run_length=0)
    with pytest.raises(ValueError, match="probability_threshold"):
        result.alarms(0.0)



def _scalar_bocpd_reference(
    observations,
    *,
    hazard,
    max_run_length,
    prior_mean=0.0,
    prior_strength=1.0,
    prior_shape=2.0,
    prior_scale=0.5,
):
    """Deliberately scalar BOCPD oracle for short-sequence differential tests."""
    def predictive_log_density(value, state):
        mean, strength, shape, scale = state
        return (
            math.lgamma(shape + 0.5)
            - math.lgamma(shape)
            + 0.5 * (
                math.log(strength)
                - math.log(strength + 1.0)
                - math.log(math.pi)
                - math.log(scale)
            )
            - (shape + 0.5)
            * math.log1p(
                strength * (value - mean) ** 2
                / (2.0 * scale * (strength + 1.0))
            )
        )

    def update(value, state):
        mean, strength, shape, scale = state
        new_strength = strength + 1.0
        delta = value - mean
        return (
            mean + delta / new_strength,
            new_strength,
            shape + 0.5,
            scale + 0.5 * strength * delta**2 / new_strength,
        )

    prior = (prior_mean, prior_strength, prior_shape, prior_scale)
    states = None
    trace = []
    for value in observations:
        if states is None:
            states = [(1.0, update(value, prior))]
            trace.append(None)
            continue

        growth_count = min(len(states), max_run_length)
        log_masses = [
            math.log(hazard) + predictive_log_density(value, prior)
        ]
        for probability, state in states[:growth_count]:
            log_masses.append(
                math.log(probability)
                + math.log1p(-hazard)
                + predictive_log_density(value, state)
            )
        shift = max(log_masses)
        relative = [math.exp(item - shift) for item in log_masses]
        denominator = sum(relative)
        next_probabilities = [item / denominator for item in relative]

        next_states = [(next_probabilities[0], update(value, prior))]
        for i, (_, state) in enumerate(states[:growth_count], start=1):
            next_states.append(
                (next_probabilities[i], update(value, state))
            )
        states = next_states
        trace.append(next_probabilities[0])
    return trace


def test_bocpd_matches_an_independent_scalar_reference():
    values = [0.2, -0.1, 0.3, 1.5, -0.4, 0.1]
    expected = _scalar_bocpd_reference(
        values, hazard=0.1, max_run_length=3
    )
    actual = bocpd_detect(
        values, hazard=0.1, max_run_length=3
    )

    actual_probabilities = [
        point.change_probability for point in actual.points
    ]
    assert actual_probabilities == pytest.approx(expected, abs=1e-12)


def test_incremental_cusum_matches_batch_trace_exactly():
    observations = [0.1, 0.4, 0.8, None, 1.1, 0.9, -0.2, -1.0, -1.2]
    expected = cusum_detect(observations, missing_policy="reset")
    tracker = CusumTracker(missing_policy="reset")
    actual = tuple(tracker.update(value) for value in observations)
    assert actual == expected.points


def test_incremental_bocpd_matches_batch_trace_exactly():
    observations = [0.1, 0.2, -0.1, None, 0.0, 0.8, 1.0, 0.9, 0.7]
    expected = bocpd_detect(
        observations, hazard=0.05, max_run_length=8, missing_policy="reset"
    )
    tracker = BocpdTracker(
        hazard=0.05, max_run_length=8, missing_policy="reset"
    )
    actual = tuple(tracker.update(value) for value in observations)
    assert actual == expected.points
