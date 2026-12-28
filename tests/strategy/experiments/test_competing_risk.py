"""Independent tests for the discrete-time competing-risk model."""

from __future__ import annotations

import numpy as np
import pytest

from nooshare_core.strategy.experiments.competing_risk import (
    cumulative_incidence,
    fit_competing_risk_logit,
)


def test_competing_risk_logit_separates_upside_and_downside_covariates():
    x = np.linspace(-3.0, 3.0, 241).reshape(-1, 1)
    outcomes = np.zeros(x.shape[0], dtype=int)
    outcomes[x[:, 0] < -0.75] = 2
    outcomes[x[:, 0] > 0.75] = 1

    model = fit_competing_risk_logit(x, outcomes, l2_penalty=0.3)
    probabilities = model.predict_proba([[-2.0], [0.0], [2.0]])

    assert probabilities.shape == (3, 3)
    assert np.all(np.isfinite(probabilities))
    assert np.all(probabilities >= 0.0)
    assert np.allclose(probabilities.sum(axis=1), 1.0, atol=1e-12)
    assert probabilities[0, 2] > probabilities[0, 1]
    assert probabilities[2, 1] > probabilities[2, 2]
    assert model.n_features == 1
    assert len(model.coefficients) == 2  # one feature plus intercept


def test_competing_risk_prediction_rejects_feature_contract_mismatch():
    x = np.linspace(-2.0, 2.0, 40).reshape(-1, 1)
    outcomes = np.where(x[:, 0] > 0.0, 1, 2)
    model = fit_competing_risk_logit(x, outcomes, l2_penalty=0.5)

    with pytest.raises(ValueError, match="expected 1 features"):
        model.predict_proba([[1.0, 2.0]])


def test_competing_risk_requires_valid_training_labels():
    x = [[0.0], [1.0], [2.0]]
    with pytest.raises(ValueError, match="outcomes must use 0=event-free"):
        fit_competing_risk_logit(x, [0, 1, 3])
    with pytest.raises(ValueError, match="at least two outcome classes"):
        fit_competing_risk_logit(x, [0, 0, 0])


def test_cumulative_incidence_uses_survival_weighting_between_competing_causes():
    result = cumulative_incidence(
        np.asarray([[0.80, 0.15, 0.05], [0.80, 0.15, 0.05]])
    )

    assert result.upside_probability == pytest.approx(0.27)
    assert result.downside_probability == pytest.approx(0.09)
    assert result.event_free_probability == pytest.approx(0.64)
    assert (
        result.upside_probability
        + result.downside_probability
        + result.event_free_probability
    ) == pytest.approx(1.0)
    assert result.upside_path == pytest.approx((0.15, 0.27))
    assert result.downside_path == pytest.approx((0.05, 0.09))


def test_cumulative_incidence_rejects_invalid_hazard_probabilities():
    with pytest.raises(ValueError, match="sum to 1"):
        cumulative_incidence([[0.7, 0.2, 0.2]])
    with pytest.raises(ValueError, match="in \[0, 1\]"):
        cumulative_incidence([[1.1, -0.1, 0.0]])
