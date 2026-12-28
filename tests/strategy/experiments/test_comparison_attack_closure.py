"""Attack tests for the four comparison-correctness defects found in review.

Written BEFORE the production fix: every test here must fail at head
`9b7b3ec88f47cb3aebc47d585dd5053cd3c003b9` and pass after it. Each prohibition is
verified by attempting the forbidden comparison and observing the refusal (Noos
verification-boundary §1).

Two of these attacks (``variant_params``, ``persisted_path_configs``) cannot even
be expressed against the pre-fix ``RunEvidence``; they fail with ``TypeError`` at
the old head, which is itself the evidence that the contract had no binding to
the run's actual parameters or to real persisted path records.

Defects under attack:
  A  ``compare_runs`` never verifies each side against its OWN plan, so two runs
     that consistently violate the shared contract compare as COMPARABLE.
  A' a tampered plan hash that is identical on both sides passes by equality.
  B  the controlled value is read from ``plan.features[0].period`` instead of the
     run's actual Variant parameters, and a derived-identity difference is
     accepted even when the controlled values are equal.
  B' a missing plugin identity in the plan passes by omission.
  D  path configuration identity is read from ``result_summary`` instead of the
     persisted evaluation / backtest records.
"""

from __future__ import annotations

from dataclasses import replace

from nooshare_core.strategy.experiments.comparison import (
    PORTFOLIO_BACKTEST,
    SIGNAL_EVALUATION,
    ComparisonStatus,
    DerivedInput,
    RunEvidence,
    compare_runs,
    partition_comparison_group,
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
    plan_mapping,
)

OTHER_DATASET_ID = "0d7aa81a-4b2a-427b-b69d-82c6fbb8a306"
OTHER_UNIVERSE_HASH = "5" * 64
TAMPERED_PLAN_HASH = "c" * 64


def plan(period: int = 5) -> ResearchPlan:
    payload = plan_mapping()
    payload["features"][0]["period"] = period
    return ResearchPlan.from_mapping(payload)


def evidence(
    run_id: str,
    reference: ResearchPlan,
    *,
    universe_dataset_id: str | None = None,
    universe_hash: str | None = None,
    plan_sha256: str | None = None,
    feature_identity: str = FEATURE_HASH_PERIOD_5,
    feature_value: int | None = None,
    plugin_id: str = "zscore-topn",
    paths: tuple[str, ...] = (SIGNAL_EVALUATION, PORTFOLIO_BACKTEST),
    **extra,
) -> RunEvidence:
    value = reference.features[0].period if feature_value is None else feature_value
    return RunEvidence(
        strategy_run_id=run_id,
        experiment_id=reference.research.experiment_id,
        variant_id=f"variant-{value}",
        plan=reference,
        plan_sha256=reference.sha256() if plan_sha256 is None else plan_sha256,
        identity_completeness=IDENTITY_COMPLETE,
        plugin_id=plugin_id,
        plugin_version="1.4.0",
        code_sha=CODE_SHA,
        universe_dataset_id=(reference.universe.dataset_id if universe_dataset_id is None
                             else universe_dataset_id),
        universe_content_hash=(reference.universe.content_hash if universe_hash is None
                               else universe_hash),
        common_inputs={"market.daily_bar_hfq": MARKET_HASH},
        derived_inputs=(DerivedInput(product="indicators.listing_zscore",
                                     variable="period", value=value,
                                     identity=feature_identity),),
        output_identity="9" * 64,
        path_config_sha256={SIGNAL_EVALUATION: EVAL_CONFIG_HASH,
                            PORTFOLIO_BACKTEST: "f" * 64},
        available_paths=paths,
        **extra,
    )


# ------------------------------------------------- A: both sides violate the plan

def test_two_runs_consistently_violating_their_own_plan_are_not_comparable() -> None:
    """Agreement between two non-conforming runs is not conformance.

    Both runs consumed a Universe Dataset the shared plan does not declare. They
    agree with each other, so a pairwise-only comparison says COMPARABLE.
    """
    reference = plan()
    left = evidence("srun-a-left", reference, universe_dataset_id=OTHER_DATASET_ID,
                    universe_hash=OTHER_UNIVERSE_HASH)
    right = evidence("srun-a-right", reference, universe_dataset_id=OTHER_DATASET_ID,
                     universe_hash=OTHER_UNIVERSE_HASH)
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is not ComparisonStatus.COMPARABLE, verdict.report()
    located = [item for item in verdict.differences
               if item.field_path in ("universe.dataset_id", "universe.content_hash")]
    assert located, f"the violation must be located by field: {verdict.report()}"
    assert all(not item.allowed for item in located)
    group = partition_comparison_group([left, right], path=SIGNAL_EVALUATION)
    assert len(group.comparable) <= 1, "non-conforming runs must not form a comparison group"


def test_both_plan_hashes_tampered_to_the_same_value_are_not_comparable() -> None:
    """A shared tampered hash must be recomputed, not compared for equality."""
    reference = plan()
    left = evidence("srun-b-left", reference, plan_sha256=TAMPERED_PLAN_HASH)
    right = evidence("srun-b-right", reference, plan_sha256=TAMPERED_PLAN_HASH)
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is not ComparisonStatus.COMPARABLE, verdict.report()
    report = verdict.report()
    assert (
        any("research_plan_sha256" in item["field"] for item in report["differences"])
        or any("plan hash" in reason for reason in report["incomplete_reasons"])
    ), report


# --------------------------------------- B: controlled value must come from the run

def test_same_controlled_value_with_different_feature_identity_is_not_comparable() -> None:
    """period 10 on both sides, different feature hashes: nothing explains the gap."""
    reference = plan(period=10)
    left = evidence("srun-c-left", reference, feature_identity=FEATURE_HASH_PERIOD_10,
                    feature_value=10)
    right = evidence("srun-c-right", reference, feature_identity="7" * 64, feature_value=10)
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is not ComparisonStatus.COMPARABLE, verdict.report()
    derived = [item for item in verdict.differences if item.field_path.startswith("derived_input[")]
    assert derived and all(not item.allowed for item in derived), verdict.report()


def test_reported_controlled_value_contradicting_actual_params_is_refused() -> None:
    """The plan/derived value says 5; the run's actual Variant params say 10."""
    reference = plan(period=5)
    left = evidence("srun-e-left", reference, feature_value=5, variant_params={"period": 5})
    right = evidence("srun-e-right", reference, feature_identity=FEATURE_HASH_PERIOD_10,
                     feature_value=5, variant_params={"period": 10})
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is not ComparisonStatus.COMPARABLE, verdict.report()


def test_missing_plugin_identity_is_not_silently_accepted() -> None:
    """A plan declaring no plugin identity must not pass by omission."""
    payload = plan_mapping()
    payload["strategy_identity"] = {"code_sha": CODE_SHA}
    reference = ResearchPlan.from_mapping(payload)
    left = evidence("srun-f-left", reference)
    right = evidence("srun-f-right", reference, feature_identity=FEATURE_HASH_PERIOD_10,
                     feature_value=10, plugin_id="a-different-plugin")
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is not ComparisonStatus.COMPARABLE, verdict.report()
    assert any(item.field_path == "strategy_identity.plugin_id" and not item.allowed
               for item in verdict.differences), verdict.report()


# ------------------------------------------- D: path identity must be real evidence

def test_path_configuration_without_a_persisted_record_is_insufficient() -> None:
    """A summary-declared config hash with no persisted record is not evidence."""
    reference = plan()
    left = evidence("srun-d-left", reference, persisted_path_configs=(SIGNAL_EVALUATION,))
    right = evidence("srun-d-right", reference, feature_identity=FEATURE_HASH_PERIOD_10,
                     feature_value=10, persisted_path_configs=())
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status in (ComparisonStatus.INCOMPLETE_EVIDENCE, ComparisonStatus.BLOCKED), (
        verdict.report()
    )


def test_a_path_with_no_persisted_result_blocks_and_is_not_substituted() -> None:
    reference = plan()
    left = evidence("srun-g-left", reference)
    right = evidence("srun-g-right", reference, feature_identity=FEATURE_HASH_PERIOD_10,
                     feature_value=10, paths=(PORTFOLIO_BACKTEST,))
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.BLOCKED, verdict.report()
    assert any("cannot substitute" in reason for reason in verdict.blocked_reasons)


def test_group_formation_refuses_runs_that_fail_their_own_contract() -> None:
    """The comparison entry point, not just the pairwise call, must gate."""
    reference = plan()
    good = evidence("srun-h-good", reference)
    bad = evidence("srun-h-bad", reference, feature_identity=FEATURE_HASH_PERIOD_10,
                   feature_value=10, universe_dataset_id=OTHER_DATASET_ID,
                   universe_hash=OTHER_UNIVERSE_HASH)
    group = partition_comparison_group([good, bad], path=SIGNAL_EVALUATION)
    assert group.comparable == ("srun-h-good",)
    assert [run_id for run_id, _ in group.excluded] == ["srun-h-bad"]
    assert group.excluded[0][1].status is ComparisonStatus.NOT_COMPARABLE
