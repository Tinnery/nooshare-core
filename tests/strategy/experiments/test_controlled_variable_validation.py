"""R2.3 — Variant controlled-variable validation (Design Phase 2 §R2.3).

Every prohibition below is verified by attempting it (Noos verification-boundary
§1): a conformance test that only shows the allowed path would prove nothing
about the forbidden ones.
"""

from __future__ import annotations

from typing import Any

import pytest

from nooshare_core.strategy.experiments.comparison import (
    PORTFOLIO_BACKTEST,
    SIGNAL_EVALUATION,
    ComparisonStatus,
    DerivedInput,
    InputIdentityClass,
    RunEvidence,
    classify_input_identities,
    validate_run_against_plan,
)
from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_COMPLETE,
    ResearchPlan,
)
from tests.strategy.experiments.research_plan_fixtures import (
    CODE_SHA,
    EVAL_CONFIG_HASH,
    FEATURE_HASH_PERIOD_10,
    FEATURE_HASH_PERIOD_5,
    MARKET_HASH,
    UNIVERSE_HASH,
    plan_mapping,
)

DATASET_ID = "989b7b27-7bb7-404f-b636-81d05b8e2d7f"


def plan(**overrides: Any) -> ResearchPlan:
    return ResearchPlan.from_mapping(plan_mapping(**overrides))


def evidence(
    reference: ResearchPlan,
    *,
    period: int = 5,
    feature_identity: str = FEATURE_HASH_PERIOD_5,
    market_identity: str = MARKET_HASH,
    universe_dataset_id: str | None = DATASET_ID,
    universe_hash: str | None = UNIVERSE_HASH,
    plugin_id: str = "zscore-topn",
    plugin_version: str = "1.4.0",
    code_sha: str | None = CODE_SHA,
    output_identity: str = "9" * 64,
) -> RunEvidence:
    """Evidence for a run that consumed ``reference``'s common conditions.

    ``period`` is the run's ACTUAL Variant parameter, and it is the only source
    the controlled value may come from — the plan's own reference value is never
    used as evidence of what the run consumed.
    """
    common, derived = classify_input_identities(
        reference,
        (
            {"kind": "market", "source_product": "market.daily_bar_hfq",
             "content_hash": market_identity},
            {"kind": "feature", "source_product": "indicators.listing_zscore",
             "content_hash": feature_identity},
        ),
        actual_values={"period": period},
    )
    return RunEvidence(
        strategy_run_id=f"srun-period-{period}",
        experiment_id=reference.research.experiment_id,
        variant_id=f"variant-{period}",
        plan=reference,
        plan_sha256=reference.sha256(),
        identity_completeness=IDENTITY_COMPLETE,
        plugin_id=plugin_id,
        plugin_version=plugin_version,
        code_sha=code_sha,
        universe_dataset_id=universe_dataset_id,
        universe_content_hash=universe_hash,
        common_inputs=common,
        derived_inputs=derived,
        output_identity=output_identity,
        path_config_sha256={SIGNAL_EVALUATION: EVAL_CONFIG_HASH,
                            PORTFOLIO_BACKTEST: "f" * 64},
        available_paths=(SIGNAL_EVALUATION, PORTFOLIO_BACKTEST),
        variant_params={"period": period},
        persisted_path_configs=(SIGNAL_EVALUATION, PORTFOLIO_BACKTEST),
    )


def status_of(verdict) -> str:
    return verdict.status.value


# ------------------------------------------------------- B. forbidden changes

@pytest.mark.parametrize(
    "mutation, expected_field",
    [
        ({"universe_dataset_id": "0d8aa81a-4b2a-427b-b69d-82c6fbb8a306"}, "universe.dataset_id"),
        ({"universe_hash": "5" * 64}, "universe.content_hash"),
        ({"plugin_id": "zscore-topn-v2"}, "strategy_identity.plugin_id"),
        ({"plugin_version": "9.9.9"}, "strategy_identity.plugin_version"),
        ({"code_sha": "2" * 40}, "strategy_identity.code_sha"),
        ({"market_identity": "6" * 64}, "market_data[market.daily_bar_hfq].identity"),
    ],
)
def test_undeclared_common_condition_change_is_refused(mutation, expected_field) -> None:
    reference = plan()
    verdict = validate_run_against_plan(reference, evidence(reference, **mutation))
    assert status_of(verdict) == "NOT_COMPARABLE"
    assert not verdict.allowed_into_comparison
    located = [item for item in verdict.differences if item.field_path == expected_field]
    assert located, f"the refusal must locate {expected_field}: {verdict.report()}"
    assert located[0].controlled is False
    assert located[0].allowed is False
    assert located[0].baseline is not None and located[0].actual is not None


def test_changing_the_date_window_is_refused() -> None:
    """The signal window is a common condition; a Variant may not move it."""
    baseline = plan()
    narrowed = plan(date_scope={**plan_mapping()["date_scope"], "signal_end": "2024-03-28"})
    verdict = validate_run_against_plan(
        baseline, evidence(narrowed),
    )
    # The run's own plan differs from the Experiment plan it claims to follow.
    assert status_of(verdict) == "NOT_COMPARABLE"
    assert any(item.field_path == "research_plan_sha256" for item in verdict.differences)


def test_changing_the_st_policy_is_refused() -> None:
    baseline = plan()
    other_policy = {**plan_mapping()["research_policy"], "policy_sha256": "8" * 64}
    verdict = validate_run_against_plan(baseline, evidence(plan(research_policy=other_policy)))
    assert status_of(verdict) == "NOT_COMPARABLE"


def test_changing_the_formula_version_is_refused() -> None:
    baseline = plan()
    other_formula = [{**plan_mapping()["features"][0], "formula_version": "zscore-v3"}]
    verdict = validate_run_against_plan(baseline, evidence(plan(features=other_formula)))
    assert status_of(verdict) == "NOT_COMPARABLE"


def test_changing_an_undeclared_parameter_is_refused() -> None:
    """``top_n`` is not a declared controlled variable, so it may not vary."""
    baseline = plan()
    declared = plan_mapping()
    declared["comparison"]["controlled_variables"].append(
        {"name": "top_n", "field_path": "features[].top_n", "allowed_values": [10, 20]}
    )
    # A plan that declares top_n accepts a change; the baseline plan does not.
    accepted = validate_run_against_plan(
        ResearchPlan.from_mapping(declared),
        evidence(ResearchPlan.from_mapping(declared)),
    )
    assert status_of(accepted) == "COMPARABLE"

    forbidden = validate_run_against_plan(baseline, evidence(plan(
        comparison={"controlled_variables": [
            {"name": "top_n", "field_path": "features[].top_n", "allowed_values": [10, 20]},
        ]},
    )))
    # The variant now declares a different controlled set than the Experiment plan.
    assert status_of(forbidden) == "NOT_COMPARABLE"


def test_controlled_value_outside_its_allowed_domain_is_refused() -> None:
    """A declared variable is still refused when the RUN leaves its allowed domain.

    One shared Experiment plan (reference period 5, allowed {5,10,20,40,60,120});
    the Variant actually consumed period 7. The plan is not restated per Variant —
    only the actual parameter varies, and 7 is outside the declared domain.
    """
    shared = plan()
    verdict = validate_run_against_plan(
        shared, evidence(shared, period=7, feature_identity="7" * 64)
    )
    assert status_of(verdict) == "NOT_COMPARABLE"
    located = [item for item in verdict.differences
               if item.identity_class == InputIdentityClass.CONTROLLED_DERIVED.value]
    assert located and located[0].controlled is True and located[0].allowed is False
    assert "outside its declared allowed values" in located[0].reason


def test_derived_input_on_an_undeclared_variable_is_refused() -> None:
    reference = plan()
    hostile = RunEvidence(
        strategy_run_id="srun-hostile",
        experiment_id=reference.research.experiment_id,
        variant_id="variant-hostile",
        plan=reference,
        plan_sha256=reference.sha256(),
        identity_completeness=IDENTITY_COMPLETE,
        plugin_id="zscore-topn",
        plugin_version="1.4.0",
        code_sha=CODE_SHA,
        universe_dataset_id=DATASET_ID,
        universe_content_hash=UNIVERSE_HASH,
        common_inputs={"market.daily_bar_hfq": MARKET_HASH},
        derived_inputs=(DerivedInput(product="indicators.listing_zscore",
                                     variable="entry_threshold", value=2.5,
                                     identity="3" * 64),),
        output_identity="9" * 64,
        available_paths=(SIGNAL_EVALUATION,),
    )
    verdict = validate_run_against_plan(reference, hostile)
    assert status_of(verdict) == "NOT_COMPARABLE"
    assert any("does not declare" in item.reason for item in verdict.differences)


# --------------------------------------------------------- C. allowed changes

def test_declared_period_variation_is_comparable_and_explained() -> None:
    baseline = plan()
    verdict = validate_run_against_plan(
        baseline, evidence(baseline, period=10, feature_identity=FEATURE_HASH_PERIOD_10)
    )
    assert status_of(verdict) == "COMPARABLE"
    assert verdict.allowed_into_comparison


def test_feature_identity_may_differ_when_the_variable_explains_it() -> None:
    """A derived feature product differs per period; the raw input may not.

    Both runs inherit ONE common plan; only their actual parameters differ.
    """
    shared = plan()
    left_evidence = evidence(shared, period=5, feature_identity=FEATURE_HASH_PERIOD_5)
    right_evidence = evidence(shared, period=10, feature_identity=FEATURE_HASH_PERIOD_10)
    from nooshare_core.strategy.experiments.comparison import compare_runs

    verdict = compare_runs(left_evidence, right_evidence, path=SIGNAL_EVALUATION)
    derived = [item for item in verdict.differences
               if item.identity_class == InputIdentityClass.CONTROLLED_DERIVED.value]
    assert derived and all(item.allowed for item in derived)
    assert status_of(verdict) == "COMPARABLE"


def test_raw_market_identity_must_still_match_across_variants() -> None:
    from nooshare_core.strategy.experiments.comparison import compare_runs

    shared = plan()
    left = evidence(shared, period=5)
    right = evidence(shared, period=10, feature_identity=FEATURE_HASH_PERIOD_10,
                     market_identity="6" * 64)
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert status_of(verdict) == "NOT_COMPARABLE"
    assert any(item.field_path == "market_data[market.daily_bar_hfq].identity"
               and not item.allowed for item in verdict.differences)


def test_each_run_keeps_its_own_output_identity() -> None:
    from nooshare_core.strategy.experiments.comparison import compare_runs

    reference = plan()
    left = evidence(reference, period=5, output_identity="9" * 64)
    right = evidence(reference, period=10, feature_identity=FEATURE_HASH_PERIOD_10,
                     output_identity="8" * 64)
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    outputs = [item for item in verdict.differences
               if item.identity_class == InputIdentityClass.RUN_OUTPUT.value]
    assert outputs and outputs[0].allowed is True
    assert status_of(verdict) == "COMPARABLE"
