"""R2.4 — the four comparison states, each with a positive and a negative case.

Design Phase 2 §R2.4: ``COMPARABLE`` / ``NOT_COMPARABLE`` / ``INCOMPLETE_EVIDENCE``
/ ``BLOCKED``, with precedence BLOCKED > INCOMPLETE_EVIDENCE > NOT_COMPARABLE,
separate comparison groups per evaluation path, and no ranking built from a run
the contract refused.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from nooshare_core.strategy.experiments.comparison import (
    PORTFOLIO_BACKTEST,
    SIGNAL_EVALUATION,
    ComparisonStatus,
    RunEvidence,
    compare_runs,
    comparison_groups,
    partition_comparison_group,
)
from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_COMPLETE,
    IDENTITY_INCOMPLETE_LEGACY_SCOPE,
    ResearchPlan,
)
from tests.strategy.experiments.research_plan_fixtures import (
    BACKTEST_CONFIG_HASH,
    CODE_SHA,
    EVAL_CONFIG_HASH,
    FEATURE_HASH_PERIOD_10,
    FEATURE_HASH_PERIOD_5,
    MARKET_HASH,
    UNIVERSE_HASH,
    plan_mapping,
)
from tests.strategy.experiments.test_controlled_variable_validation import DATASET_ID, evidence

SHA = "0123456789abcdef"


def plan_for(period: int) -> ResearchPlan:
    """One shared Experiment plan: the reference period is 5 for every Variant.

    Variants differ in their ACTUAL parameters, not in the common plan; a plan per
    Variant would let each run restate the common conditions and defeat R2.3.
    """
    payload = plan_mapping()
    payload["features"][0]["period"] = 5
    return ResearchPlan.from_mapping(payload)


def run(period: int, **kwargs: Any) -> RunEvidence:
    reference = plan_for(period)
    identity = {5: FEATURE_HASH_PERIOD_5, 10: FEATURE_HASH_PERIOD_10}.get(period, f"{period}" * 64)
    return evidence(reference, period=period, feature_identity=identity, **kwargs)


# ------------------------------------------------------------ COMPARABLE

def test_comparable_positive_case() -> None:
    verdict = compare_runs(run(5), run(10), path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.COMPARABLE
    assert verdict.allowed_into_comparison
    report = verdict.report()
    assert report["status"] == "COMPARABLE"
    assert report["path"] == SIGNAL_EVALUATION
    # The controlled difference is reported, located and explained — not hidden.
    assert any(item["is_controlled_variable"] and item["allowed"] for item in report["differences"])


def test_comparable_group_contains_both_variants() -> None:
    group = partition_comparison_group([run(5), run(10), run(20)], path=SIGNAL_EVALUATION)
    assert group.path == SIGNAL_EVALUATION
    assert len(group.comparable) == 3
    assert group.excluded == ()


# -------------------------------------------------------- NOT_COMPARABLE

def test_not_comparable_negative_case_is_located_by_field() -> None:
    hostile = run(10, market_identity="6" * 64)
    verdict = compare_runs(run(5), hostile, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.NOT_COMPARABLE
    assert not verdict.allowed_into_comparison
    located = [item for item in verdict.differences
               if item.field_path == "market_data[market.daily_bar_hfq].identity"]
    assert located, verdict.report()
    assert located[0].baseline == MARKET_HASH and located[0].actual == "6" * 64
    assert located[0].controlled is False and located[0].allowed is False
    assert located[0].reason


def test_not_comparable_runs_are_excluded_from_the_group() -> None:
    """A refused run never reaches the ranking; the report says why."""
    population = [run(5), run(10), run(20, market_identity="6" * 64)]
    group = partition_comparison_group(population, path=SIGNAL_EVALUATION)
    assert len(group.comparable) == 2
    excluded_ids = [run_id for run_id, _ in group.excluded]
    assert excluded_ids == ["srun-period-20"]
    report = group.report()
    assert report["excluded"][0]["verdict"]["status"] == "NOT_COMPARABLE"
    assert report["excluded"][0]["verdict"]["differences"]


def test_runs_from_different_experiments_are_not_comparable() -> None:
    other = replace(run(10), experiment_id="another-experiment")
    verdict = compare_runs(run(5), other, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.NOT_COMPARABLE
    assert any(item.field_path == "experiment_id" for item in verdict.differences)


# --------------------------------------------------- INCOMPLETE_EVIDENCE

def test_legacy_run_without_a_plan_is_incomplete_not_comparable() -> None:
    """Incomplete old data must never be laundered into a comparable run."""
    legacy = RunEvidence(
        strategy_run_id="srun-legacy",
        experiment_id=None,
        variant_id=None,
        plan=None,
        plan_sha256=None,
        identity_completeness=IDENTITY_INCOMPLETE_LEGACY_SCOPE,
        plugin_id="zscore-topn",
        plugin_version="1.4.0",
        code_sha=SHA * 2 + SHA * 2,
        universe_dataset_id=DATASET_ID,
        universe_content_hash=UNIVERSE_HASH,
        common_inputs={"market.daily_bar_hfq": MARKET_HASH},
        output_identity="9" * 64,
        path_config_sha256={SIGNAL_EVALUATION: EVAL_CONFIG_HASH},
        available_paths=(SIGNAL_EVALUATION,),
    )
    verdict = compare_runs(run(5), legacy, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.INCOMPLETE_EVIDENCE
    assert not verdict.allowed_into_comparison
    assert any("ResearchPlan" in reason for reason in verdict.incomplete_reasons)
    assert any("identity completeness" in reason for reason in verdict.incomplete_reasons)


def test_missing_code_sha_is_incomplete_evidence() -> None:
    verdict = compare_runs(run(5), run(10, code_sha=None), path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.INCOMPLETE_EVIDENCE
    assert any("code SHA" in reason for reason in verdict.incomplete_reasons)


def test_incomplete_runs_are_excluded_from_the_group() -> None:
    group = partition_comparison_group([run(5), run(10, code_sha=None)],
                                       path=SIGNAL_EVALUATION)
    assert len(group.comparable) == 1
    assert group.excluded[0][1].status is ComparisonStatus.INCOMPLETE_EVIDENCE


# --------------------------------------------------------------- BLOCKED

def test_missing_evaluation_result_blocks_instead_of_substituting() -> None:
    """No signal-evaluation result → BLOCKED; the backtest result may not stand in."""
    only_backtest = replace(run(10), available_paths=(PORTFOLIO_BACKTEST,))
    verdict = compare_runs(run(5), only_backtest, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.BLOCKED
    assert not verdict.allowed_into_comparison
    assert any("cannot substitute" in reason for reason in verdict.blocked_reasons)


def test_blocked_takes_precedence_over_incomplete_and_not_comparable() -> None:
    """Precedence is BLOCKED > INCOMPLETE_EVIDENCE > NOT_COMPARABLE."""
    broken = RunEvidence(
        strategy_run_id="srun-broken",
        experiment_id=None,
        variant_id=None,
        plan=None,
        plan_sha256=None,
        identity_completeness=IDENTITY_INCOMPLETE_LEGACY_SCOPE,
        common_inputs={},
        available_paths=(),  # nothing to compare at all
    )
    hostile = run(10, market_identity="6" * 64)
    verdict = compare_runs(hostile, broken, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.BLOCKED

    incomplete_and_hostile = replace(hostile, plan=None, plan_sha256=None,
                                     identity_completeness=IDENTITY_INCOMPLETE_LEGACY_SCOPE)
    verdict = compare_runs(run(5), incomplete_and_hostile, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.INCOMPLETE_EVIDENCE


def test_unknown_path_is_blocked_not_silently_accepted() -> None:
    verdict = compare_runs(run(5), run(10), path="combined_ranking")
    assert verdict.status is ComparisonStatus.BLOCKED
    assert any("unknown evaluation path" in reason for reason in verdict.blocked_reasons)
    with pytest.raises(ValueError, match="path must be one of"):
        partition_comparison_group([run(5)], path="combined_ranking")


def test_no_run_at_all_for_a_path_blocks_the_whole_group() -> None:
    group = partition_comparison_group([replace(run(5), available_paths=())],
                                       path=SIGNAL_EVALUATION)
    assert group.comparable == ()
    assert group.excluded and group.excluded[0][1].status is ComparisonStatus.BLOCKED


# ------------------------------------------- two paths never merge into one

def test_the_two_evaluation_paths_form_separate_groups() -> None:
    """HFQ forward returns and raw execution returns are never one ranking."""
    population = [run(5), run(10)]
    evaluation_group, backtest_group = comparison_groups(population)
    assert evaluation_group.path == SIGNAL_EVALUATION
    assert backtest_group.path == PORTFOLIO_BACKTEST
    assert evaluation_group.comparable == backtest_group.comparable == (
        "srun-period-5", "srun-period-10"
    )
    # Each group is reported separately; there is no merged score anywhere.
    assert evaluation_group.report()["path"] != backtest_group.report()["path"]


def test_the_other_paths_configuration_does_not_pollute_this_group() -> None:
    """A different portfolio config must not break a signal-evaluation group..."""
    left = run(5)
    right = replace(run(10), path_config_sha256={
        SIGNAL_EVALUATION: EVAL_CONFIG_HASH, PORTFOLIO_BACKTEST: "5" * 64,
    })
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.COMPARABLE
    tolerated = [item for item in verdict.differences
                 if item.field_path == f"evaluation.{PORTFOLIO_BACKTEST}.config_sha256"]
    assert tolerated and tolerated[0].allowed is True

    """...but it does break the portfolio group, on its own path."""
    portfolio = compare_runs(left, right, path=PORTFOLIO_BACKTEST)
    assert portfolio.status is ComparisonStatus.NOT_COMPARABLE
    assert any(item.field_path == f"evaluation.{PORTFOLIO_BACKTEST}.config_sha256"
               and not item.allowed for item in portfolio.differences)


def test_same_path_configuration_difference_splits_the_group() -> None:
    left = run(5)
    right = replace(run(10), path_config_sha256={
        SIGNAL_EVALUATION: "4" * 64, PORTFOLIO_BACKTEST: BACKTEST_CONFIG_HASH,
    })
    group = partition_comparison_group([left, right], path=SIGNAL_EVALUATION)
    assert len(group.comparable) == 1
    assert group.excluded[0][1].status is ComparisonStatus.NOT_COMPARABLE


def test_report_shape_carries_every_required_field() -> None:
    """Design §R2.4 failure report: field, both values, controlled, reason, allowed."""
    verdict = compare_runs(run(5), run(10, universe_hash="5" * 64), path=SIGNAL_EVALUATION)
    report = verdict.report()
    assert set(report) == {
        "status", "path", "baseline_run_id", "candidate_run_id",
        "allowed_into_comparison", "differences", "incomplete_reasons", "blocked_reasons",
    }
    forbidden = [item for item in report["differences"] if not item["allowed"]]
    assert forbidden
    assert set(forbidden[0]) == {
        "field", "baseline_value", "actual_value", "is_controlled_variable",
        "reason", "allowed", "identity_class",
    }


def test_identity_completeness_is_carried_not_assumed() -> None:
    complete = run(5)
    assert complete.identity_completeness == IDENTITY_COMPLETE
    assert CODE_SHA == complete.code_sha
