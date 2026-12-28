"""Pure online change-point detectors for standardized research streams.

The caller supplies one causal, already-standardized observation per listing-day.
This module owns only sequential detection: it does not read market data, compute
technical indicators, impute bars, choose thresholds from outcomes, or persist
signals. Missing observations are explicit and follow a declared reset/skip rule.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

MissingPolicy = Literal["reset", "skip"]
ChangeDirection = Literal["positive", "negative", "both"]


@dataclass(frozen=True)
class CusumPoint:
    """CUSUM state after one input position."""

    index: int
    value: float | None
    positive_statistic: float | None
    negative_statistic: float | None
    direction: ChangeDirection | None


@dataclass(frozen=True)
class CusumResult:
    """Immutable CUSUM trace; event indices are positions in the input sequence."""

    points: tuple[CusumPoint, ...]

    @property
    def events(self) -> tuple[CusumPoint, ...]:
        return tuple(point for point in self.points if point.direction is not None)


@dataclass(frozen=True)
class BocpdPoint:
    """Bayesian online change-point probability after one input position."""

    index: int
    value: float | None
    change_probability: float | None
    most_likely_run_length: int | None


@dataclass(frozen=True)
class BocpdResult:
    """Immutable BOCPD trace."""

    points: tuple[BocpdPoint, ...]

    def alarms(self, probability_threshold: float = 0.5) -> tuple[BocpdPoint, ...]:
        """Return posterior change-point alarms, excluding segment initializers."""
        if (
            isinstance(probability_threshold, bool)
            or not isinstance(probability_threshold, (int, float))
            or not math.isfinite(float(probability_threshold))
            or not 0.0 < float(probability_threshold) <= 1.0
        ):
            raise ValueError("probability_threshold must be finite and in (0, 1]")
        return tuple(
            point
            for point in self.points
            if point.change_probability is not None
            and point.change_probability >= float(probability_threshold)
        )


def _finite_number(value: object, *, index: int) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
        raise TypeError(f"observation at index {index} must be a real number or None")
    result = float(value)
    return result if math.isfinite(result) else None


def _positive_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    if not math.isfinite(float(value)) or float(value) <= 0:
        raise ValueError(f"{name} must be finite and > 0")


class CusumTracker:
    """Incremental Page CUSUM state for one listing and one feature stream."""

    def __init__(
        self,
        *,
        allowance: float = 0.5,
        threshold: float = 5.0,
        missing_policy: MissingPolicy = "reset",
        reset_after_alarm: bool = True,
    ) -> None:
        _positive_finite("threshold", threshold)
        if isinstance(allowance, bool) or not isinstance(allowance, (int, float)):
            raise TypeError("allowance must be a real number")
        if not math.isfinite(float(allowance)) or allowance < 0:
            raise ValueError("allowance must be finite and >= 0")
        if missing_policy not in ("reset", "skip"):
            raise ValueError("missing_policy must be 'reset' or 'skip'")
        if not isinstance(reset_after_alarm, bool):
            raise TypeError("reset_after_alarm must be bool")
        self.allowance = float(allowance)
        self.threshold = float(threshold)
        self.missing_policy = missing_policy
        self.reset_after_alarm = reset_after_alarm
        self.positive = 0.0
        self.negative = 0.0
        self.index = 0

    def update(self, raw: float | None) -> CusumPoint:
        index = self.index
        self.index += 1
        value = _finite_number(raw, index=index)
        if value is None:
            if self.missing_policy == "reset":
                self.positive = 0.0
                self.negative = 0.0
            return CusumPoint(
                index=index,
                value=None,
                positive_statistic=self.positive,
                negative_statistic=self.negative,
                direction=None,
            )

        self.positive = max(0.0, self.positive + value - self.allowance)
        self.negative = min(0.0, self.negative + value + self.allowance)
        positive_crossed = self.positive >= self.threshold
        negative_crossed = self.negative <= -self.threshold
        if positive_crossed and negative_crossed:
            direction: ChangeDirection | None = "both"
        elif positive_crossed:
            direction = "positive"
        elif negative_crossed:
            direction = "negative"
        else:
            direction = None

        point = CusumPoint(
            index=index,
            value=value,
            positive_statistic=self.positive,
            negative_statistic=self.negative,
            direction=direction,
        )
        if direction is not None and self.reset_after_alarm:
            self.positive = 0.0
            self.negative = 0.0
        return point


def cusum_detect(
    observations: Sequence[float | None],
    *,
    allowance: float = 0.5,
    threshold: float = 5.0,
    missing_policy: MissingPolicy = "reset",
    reset_after_alarm: bool = True,
) -> CusumResult:
    """Run two-sided Page CUSUM over a causal standardized innovation stream."""
    tracker = CusumTracker(
        allowance=allowance,
        threshold=threshold,
        missing_policy=missing_policy,
        reset_after_alarm=reset_after_alarm,
    )
    return CusumResult(points=tuple(tracker.update(value) for value in observations))
def _student_t_logpdf(
    value: float,
    mean: np.ndarray,
    strength: np.ndarray,
    shape: np.ndarray,
    scale: np.ndarray,
) -> np.ndarray:
    """Predictive log-density under a Normal-Inverse-Gamma posterior."""
    gamma_terms = np.fromiter(
        (
            math.lgamma(float(alpha) + 0.5) - math.lgamma(float(alpha))
            for alpha in shape
        ),
        dtype=float,
        count=shape.size,
    )
    log_constant = 0.5 * (
        np.log(strength)
        - np.log(strength + 1.0)
        - math.log(math.pi)
        - np.log(scale)
    )
    quadratic = (
        strength * np.square(value - mean)
        / (2.0 * scale * (strength + 1.0))
    )
    return gamma_terms + log_constant - (shape + 0.5) * np.log1p(quadratic)


def _update_normal_inverse_gamma(
    value: float,
    mean: np.ndarray,
    strength: np.ndarray,
    shape: np.ndarray,
    scale: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    new_strength = strength + 1.0
    delta = value - mean
    new_mean = mean + delta / new_strength
    new_shape = shape + 0.5
    new_scale = scale + 0.5 * strength * np.square(delta) / new_strength
    return new_mean, new_strength, new_shape, new_scale


class BocpdTracker:
    """Incremental truncated BOCPD posterior for one univariate feature stream."""

    def __init__(
        self,
        *,
        hazard: float = 1.0 / 250.0,
        max_run_length: int = 250,
        prior_mean: float = 0.0,
        prior_strength: float = 1.0,
        prior_shape: float = 2.0,
        prior_scale: float = 0.5,
        missing_policy: MissingPolicy = "reset",
    ) -> None:
        if isinstance(hazard, bool) or not isinstance(hazard, (int, float)):
            raise TypeError("hazard must be a real number")
        if not math.isfinite(float(hazard)) or not 0.0 < float(hazard) < 1.0:
            raise ValueError("hazard must be finite and strictly between 0 and 1")
        if isinstance(max_run_length, bool) or not isinstance(max_run_length, int):
            raise TypeError("max_run_length must be an integer")
        if max_run_length < 1:
            raise ValueError("max_run_length must be >= 1")
        if max_run_length > 10_000:
            raise ValueError("max_run_length must be <= 10000")
        _positive_finite("prior_strength", prior_strength)
        _positive_finite("prior_shape", prior_shape)
        _positive_finite("prior_scale", prior_scale)
        if isinstance(prior_mean, bool) or not isinstance(prior_mean, (int, float)):
            raise TypeError("prior_mean must be a real number")
        if not math.isfinite(float(prior_mean)):
            raise ValueError("prior_mean must be finite")
        if missing_policy not in ("reset", "skip"):
            raise ValueError("missing_policy must be 'reset' or 'skip'")

        self.hazard = float(hazard)
        self.max_run_length = max_run_length
        self.prior_mean = float(prior_mean)
        self.prior_strength = float(prior_strength)
        self.prior_shape = float(prior_shape)
        self.prior_scale = float(prior_scale)
        self.missing_policy = missing_policy
        self.index = 0
        self.probabilities: np.ndarray | None = None
        self.means: np.ndarray | None = None
        self.strengths: np.ndarray | None = None
        self.shapes: np.ndarray | None = None
        self.scales: np.ndarray | None = None

    def update(self, raw: float | None) -> BocpdPoint:
        index = self.index
        self.index += 1
        value = _finite_number(raw, index=index)
        if value is None:
            if self.missing_policy == "reset":
                self.probabilities = None
                self.means = self.strengths = self.shapes = self.scales = None
            return BocpdPoint(
                index=index,
                value=None,
                change_probability=None,
                most_likely_run_length=None,
            )

        base_mean = self.prior_mean
        base_strength = self.prior_strength
        base_shape = self.prior_shape
        base_scale = self.prior_scale

        if self.probabilities is None:
            self.means, self.strengths, self.shapes, self.scales = (
                _update_normal_inverse_gamma(
                    value,
                    np.asarray([base_mean], dtype=float),
                    np.asarray([base_strength], dtype=float),
                    np.asarray([base_shape], dtype=float),
                    np.asarray([base_scale], dtype=float),
                )
            )
            self.probabilities = np.asarray([1.0], dtype=float)
            return BocpdPoint(
                index=index,
                value=value,
                change_probability=None,
                most_likely_run_length=0,
            )

        assert self.means is not None
        assert self.strengths is not None
        assert self.shapes is not None
        assert self.scales is not None
        assert self.probabilities is not None

        log_predictive = _student_t_logpdf(
            value, self.means, self.strengths, self.shapes, self.scales
        )
        prior_predictive = float(
            _student_t_logpdf(
                value,
                np.asarray([base_mean], dtype=float),
                np.asarray([base_strength], dtype=float),
                np.asarray([base_shape], dtype=float),
                np.asarray([base_scale], dtype=float),
            )[0]
        )

        growth_count = min(self.probabilities.size, self.max_run_length)
        log_growth = (
            np.log(self.probabilities[:growth_count])
            + math.log1p(-self.hazard)
            + log_predictive[:growth_count]
        )
        log_change = math.log(self.hazard) + prior_predictive
        log_joint = np.concatenate((np.asarray([log_change]), log_growth))

        log_normalizer = float(np.max(log_joint))
        relative_mass = np.exp(log_joint - log_normalizer)
        normalizer = float(relative_mass.sum())
        if not math.isfinite(normalizer) or normalizer <= 0.0:
            raise FloatingPointError(
                f"BOCPD posterior normalization failed at index {index}"
            )
        next_probabilities = relative_mass / normalizer

        prior_updated = _update_normal_inverse_gamma(
            value,
            np.asarray([base_mean], dtype=float),
            np.asarray([base_strength], dtype=float),
            np.asarray([base_shape], dtype=float),
            np.asarray([base_scale], dtype=float),
        )
        growth_updated = _update_normal_inverse_gamma(
            value,
            self.means[:growth_count],
            self.strengths[:growth_count],
            self.shapes[:growth_count],
            self.scales[:growth_count],
        )
        self.means = np.concatenate((prior_updated[0], growth_updated[0]))
        self.strengths = np.concatenate((prior_updated[1], growth_updated[1]))
        self.shapes = np.concatenate((prior_updated[2], growth_updated[2]))
        self.scales = np.concatenate((prior_updated[3], growth_updated[3]))
        self.probabilities = next_probabilities

        return BocpdPoint(
            index=index,
            value=value,
            change_probability=float(self.probabilities[0]),
            most_likely_run_length=int(np.argmax(self.probabilities)),
        )


def bocpd_detect(
    observations: Sequence[float | None],
    *,
    hazard: float = 1.0 / 250.0,
    max_run_length: int = 250,
    prior_mean: float = 0.0,
    prior_strength: float = 1.0,
    prior_shape: float = 2.0,
    prior_scale: float = 0.5,
    missing_policy: MissingPolicy = "reset",
) -> BocpdResult:
    """Run truncated Bayesian Online Change Point Detection over one series."""
    tracker = BocpdTracker(
        hazard=hazard,
        max_run_length=max_run_length,
        prior_mean=prior_mean,
        prior_strength=prior_strength,
        prior_shape=prior_shape,
        prior_scale=prior_scale,
        missing_policy=missing_policy,
    )
    return BocpdResult(
        points=tuple(tracker.update(value) for value in observations)
    )


__all__ = [
    "BocpdPoint",
    "BocpdResult",
    "BocpdTracker",
    "ChangeDirection",
    "CusumPoint",
    "CusumResult",
    "CusumTracker",
    "MissingPolicy",
    "bocpd_detect",
    "cusum_detect",
]
