"""Discrete-time competing-risk estimation for event-time research.

Each training row represents one at-risk person-period interval. Labels are
0 = event-free through the interval, 1 = upside event, and 2 = downside event.
The model is a joint multinomial logit with event-free as the reference class,
so conditional probabilities for the two causes are mutually exclusive.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class CumulativeIncidence:
    """Cause-specific cumulative incidence over a sequence of risk intervals."""

    upside_probability: float
    downside_probability: float
    event_free_probability: float
    upside_path: tuple[float, ...]
    downside_path: tuple[float, ...]
    event_free_path: tuple[float, ...]


@dataclass(frozen=True)
class CompetingRiskLogit:
    """Fitted multinomial cause-specific hazard model.

    Coefficients contain one row per feature plus an intercept row, and two
    columns in the fixed order (upside, downside). The event-free class has a
    zero reference logit. Coefficients are immutable tuples, not mutable arrays.
    """

    coefficients: tuple[tuple[float, float], ...]
    n_features: int
    l2_penalty: float
    iterations: int
    converged: bool

    def predict_proba(self, features: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray:
        """Return conditional probabilities ordered [event-free, upside, downside]."""
        matrix = _feature_matrix(features)
        if matrix.shape[1] != self.n_features:
            raise ValueError(
                f"expected {self.n_features} features, received {matrix.shape[1]}"
            )
        design = np.column_stack((np.ones(matrix.shape[0]), matrix))
        weights = np.asarray(self.coefficients, dtype=float)
        logits = design @ weights
        row_max = np.maximum(0.0, np.max(logits, axis=1))
        event_free = np.exp(-row_max)
        upside = np.exp(logits[:, 0] - row_max)
        downside = np.exp(logits[:, 1] - row_max)
        denominator = event_free + upside + downside
        return np.column_stack(
            (event_free / denominator, upside / denominator, downside / denominator)
        )


def _feature_matrix(features: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray:
    try:
        matrix = np.asarray(features, dtype=float)
    except (TypeError, ValueError) as exc:
        raise TypeError("features must be a rectangular numeric matrix") from exc
    if matrix.ndim != 2 or matrix.shape[0] == 0 or matrix.shape[1] == 0:
        raise ValueError("features must be a non-empty 2D matrix")
    if not np.isfinite(matrix).all():
        raise ValueError("features must contain only finite values")
    return matrix


def _softmax_reference(logits: np.ndarray) -> np.ndarray:
    """Stable probabilities for [reference, class-1, class-2] logits."""
    row_max = np.maximum(0.0, np.max(logits, axis=1))
    reference = np.exp(-row_max)
    causes = np.exp(logits - row_max[:, None])
    denominator = reference + causes.sum(axis=1)
    return causes / denominator[:, None]


def _objective_and_gradient(
    design: np.ndarray,
    outcomes: np.ndarray,
    weights: np.ndarray,
    l2_penalty: float,
) -> tuple[float, np.ndarray]:
    logits = design @ weights
    row_max = np.maximum(0.0, np.max(logits, axis=1))
    log_partition = row_max + np.log(
        np.exp(-row_max) + np.exp(logits - row_max[:, None]).sum(axis=1)
    )
    selected_logits = np.zeros(outcomes.size, dtype=float)
    upside_mask = outcomes == 1
    downside_mask = outcomes == 2
    selected_logits[upside_mask] = logits[upside_mask, 0]
    selected_logits[downside_mask] = logits[downside_mask, 1]
    objective = float(np.mean(log_partition - selected_logits))

    penalty_weights = weights.copy()
    penalty_weights[0, :] = 0.0  # intercept is not penalized
    objective += 0.5 * l2_penalty * float(np.square(penalty_weights).sum())

    cause_probabilities = _softmax_reference(logits)
    targets = np.column_stack((upside_mask, downside_mask)).astype(float)
    gradient = design.T @ (cause_probabilities - targets) / outcomes.size
    gradient += l2_penalty * penalty_weights
    return objective, gradient


def fit_competing_risk_logit(
    features: Sequence[Sequence[float]] | np.ndarray,
    outcomes: Sequence[int] | np.ndarray,
    *,
    l2_penalty: float = 1.0,
    max_iter: int = 1000,
    tolerance: float = 1e-8,
) -> CompetingRiskLogit:
    """Fit a regularized joint multinomial cause-specific hazard model.

    No class balancing or case-control resampling is applied: predicted
    probabilities retain the training risk-set prevalence. Regularization is
    applied to feature coefficients but not the intercept. Hyperparameters and
    feature transformations must be chosen on training/validation periods only.
    """
    matrix = _feature_matrix(features)
    labels = np.asarray(outcomes)
    if labels.ndim != 1 or labels.size != matrix.shape[0]:
        raise ValueError("outcomes must be a 1D vector matching the feature rows")
    if labels.dtype.kind not in "iu" and (
        labels.dtype.kind != "f" or not np.isfinite(labels).all()
    ):
        raise TypeError("outcomes must be integer class codes 0, 1, or 2")
    if labels.dtype.kind == "b":
        raise TypeError("outcomes must be integer class codes 0, 1, or 2")
    if not np.equal(labels, np.floor(labels)).all():
        raise ValueError("outcomes must be integer class codes 0, 1, or 2")
    labels = labels.astype(int)
    if not np.isin(labels, (0, 1, 2)).all():
        raise ValueError("outcomes must use 0=event-free, 1=upside, 2=downside")
    if np.unique(labels).size < 2:
        raise ValueError("at least two outcome classes are required to fit the model")

    if isinstance(l2_penalty, bool) or not isinstance(l2_penalty, (int, float)):
        raise TypeError("l2_penalty must be a real number")
    if not math.isfinite(float(l2_penalty)) or l2_penalty < 0:
        raise ValueError("l2_penalty must be finite and >= 0")
    if isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1:
        raise ValueError("max_iter must be a positive integer")
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
        raise TypeError("tolerance must be a real number")
    if not math.isfinite(float(tolerance)) or tolerance <= 0:
        raise ValueError("tolerance must be finite and > 0")

    design = np.column_stack((np.ones(matrix.shape[0]), matrix))
    weights = np.zeros((design.shape[1], 2), dtype=float)
    penalty = float(l2_penalty)
    tol = float(tolerance)
    converged = False
    iterations = 0

    for iteration in range(1, max_iter + 1):
        objective, gradient = _objective_and_gradient(
            design, labels, weights, penalty
        )
        gradient_norm = float(np.linalg.norm(gradient))
        iterations = iteration
        if gradient_norm <= tol:
            converged = True
            break

        directional = gradient_norm * gradient_norm
        step = 1.0
        accepted = False
        for _ in range(60):
            candidate = weights - step * gradient
            candidate_objective, _ = _objective_and_gradient(
                design, labels, candidate, penalty
            )
            if candidate_objective <= objective - 1e-4 * step * directional:
                accepted = True
                break
            step *= 0.5

        if not accepted:
            break

        displacement = float(np.linalg.norm(candidate - weights))
        weights = candidate
        if displacement <= tol * (1.0 + float(np.linalg.norm(weights))):
            converged = True
            break

    coefficients = tuple(
        (float(row[0]), float(row[1])) for row in weights
    )
    return CompetingRiskLogit(
        coefficients=coefficients,
        n_features=matrix.shape[1],
        l2_penalty=penalty,
        iterations=iterations,
        converged=converged,
    )


def cumulative_incidence(
    conditional_probabilities: Sequence[Sequence[float]] | np.ndarray,
) -> CumulativeIncidence:
    """Convert daily cause probabilities into competing cumulative incidence.

    Each row is a conditional risk interval with columns
    [event-free, upside, downside]. Cause-specific incidence increments are
    weighted by the probability of surviving event-free through all earlier
    intervals. The two incidence paths plus event-free survival sum to one.
    """
    probabilities = np.asarray(conditional_probabilities, dtype=float)
    if probabilities.ndim != 2 or probabilities.shape[0] == 0 or probabilities.shape[1] != 3:
        raise ValueError("conditional_probabilities must be a non-empty (n, 3) matrix")
    if not np.isfinite(probabilities).all():
        raise ValueError("conditional probabilities must be finite")
    if (probabilities < 0.0).any() or (probabilities > 1.0).any():
        raise ValueError("conditional probabilities must be in [0, 1]")
    if not np.allclose(probabilities.sum(axis=1), 1.0, rtol=0.0, atol=1e-8):
        raise ValueError("each conditional probability row must sum to 1")

    survival = 1.0
    upside = 0.0
    downside = 0.0
    upside_path: list[float] = []
    downside_path: list[float] = []
    survival_path: list[float] = []

    for event_free_hazard, upside_hazard, downside_hazard in probabilities:
        upside += survival * float(upside_hazard)
        downside += survival * float(downside_hazard)
        survival *= float(event_free_hazard)
        upside_path.append(upside)
        downside_path.append(downside)
        survival_path.append(survival)

    return CumulativeIncidence(
        upside_probability=upside,
        downside_probability=downside,
        event_free_probability=survival,
        upside_path=tuple(upside_path),
        downside_path=tuple(downside_path),
        event_free_path=tuple(survival_path),
    )


__all__ = [
    "CompetingRiskLogit",
    "CumulativeIncidence",
    "cumulative_incidence",
    "fit_competing_risk_logit",
]
