"""R2.1 / D7 — ResearchPlan schema, canonicalization and digest contract.

Expectations are hand-computed: the canonical JSON text and its SHA-256 are
written out literally in ``test_hash_matches_independent_oracle`` and hashed
with ``hashlib`` here, never by calling the production digest function
(Noos verification-boundary §5 referent independence).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any

import pytest

from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_COMPLETE,
    IDENTITY_INCOMPLETE_LEGACY_SCOPE,
    IDENTITY_INCOMPLETE_MISSING_FIELDS,
    IDENTITY_INCOMPLETE_NO_EXPERIMENT,
    ResearchPlan,
    ResearchPlanError,
    SchemaVersionError,
    UnknownFieldError,
    canonical_json,
    classify_research_scope,
    embed_plan_in_scope,
    research_plan_from_scope,
    resolve_plan,
)
from tests.strategy.experiments.research_plan_fixtures import plan_mapping


def build(**overrides: Any) -> ResearchPlan:
    return ResearchPlan.from_mapping(plan_mapping(**overrides))


# --------------------------------------------------------------- canonical form

def test_canonical_form_is_key_order_independent() -> None:
    """Insertion order is not part of the contract; the digest must not see it."""
    forward = plan_mapping()
    reversed_order = {key: forward[key] for key in reversed(list(forward))}
    assert ResearchPlan.from_mapping(forward).canonical_json() == (
        ResearchPlan.from_mapping(reversed_order).canonical_json()
    )
    assert ResearchPlan.from_mapping(forward).sha256() == (
        ResearchPlan.from_mapping(reversed_order).sha256()
    )


def test_canonical_form_has_no_insignificant_whitespace() -> None:
    text = build().canonical_json()
    # Structural separators carry no padding; whitespace may only appear inside strings.
    assert ", " not in text and ": " not in text
    assert "\n" not in text
    outside_strings = "".join(
        part for index, part in enumerate(text.split('"')) if index % 2 == 0
    )
    assert outside_strings.strip() == outside_strings
    assert " " not in outside_strings
    assert text == json.dumps(json.loads(text), sort_keys=True, ensure_ascii=False,
                              separators=(",", ":"), allow_nan=False)


def test_hash_matches_independent_oracle() -> None:
    """The digest equals SHA-256 over a hand-written canonical text.

    The expected text below is assembled literally from the fixture values, not
    by asking the implementation to serialize itself.
    """
    plan = build()
    payload = plan.canonical()
    hand_written = (
        '{"comparison":{"controlled_variables":[{"allowed_values":[5,10,20,40,60,120],'
        '"field_path":"features[].period","name":"period"}]},'
        '"date_scope":{"maturity_horizons":[1,5,10,20],'
        '"maturity_rule":"trading_days_per_horizon",'
        '"observation_end":"2024-08-27","observation_start":"2024-01-02",'
        '"signal_end":"2024-06-28","signal_start":"2024-01-02","warmup_days":130},'
        '"evaluation":{"paths":[{"config_sha256":"' + "e" * 64 + '","horizons":[1,5,10,20],'
        '"maturity_rule":"trading_days_per_horizon","path":"signal_evaluation",'
        '"reference_price":"decision_close"},{"config_sha256":"' + "f" * 64 + '",'
        '"horizons":[],"maturity_rule":null,"path":"portfolio_backtest",'
        '"reference_price":null}]},'
        '"features":[{"formula_version":"zscore-v2","input_products":["market.daily_bar_hfq"],'
        '"name":"close_zscore","period":5,"product":"indicators.listing_zscore"}],'
        '"market_data":[{"adjustment_method":"HFQ","identity":"' + "b" * 64 + '",'
        '"product":"market.daily_bar_hfq","range_end":"2024-08-27","range_start":"2023-06-01"}],'
        '"research":{"definition_version":"1","experiment_id":"exp-zscore-period",'
        '"hypothesis":"Shorter periods decay faster; period 5 underperforms period 20 net of costs.",'
        '"research_question":"Does the z-score lookback period change ranking quality?"},'
        '"research_policy":{"layer":"strategy_research_policy",'
        '"policy_id":"st-policy-v2:exclude-on-signal-date","policy_sha256":"' + "0" * 64 + '",'
        '"policy_version":"st-policy-v2"},'
        '"schema_version":"1",'
        '"strategy_identity":{"code_sha":"' + "1" * 40 + '","plugin_id":"zscore-topn",'
        '"plugin_version":"1.4.0"},'
        '"universe":{"content_hash":"' + "a" * 64 + '",'
        '"dataset_id":"989b7b27-7bb7-404f-b636-81d05b8e2d7f",'
        '"definition_id":"a-share-common-stocks","definition_version":"1",'
        '"temporal_semantics":"valid_time"},'
        '"validation":{"holdout_end":"2024-12-31","holdout_start":"2024-07-01",'
        '"multiple_testing_strategy":"declared_none_exploratory_only",'
        '"train_end":"2023-12-29","train_start":"2023-01-03",'
        '"verification_end":"2024-06-28","verification_start":"2024-01-02"}}'
    )
    # The hand-written text must describe the same object as the implementation's.
    assert json.loads(hand_written) == payload, (
        "hand-written canonical text drifted from the resolved plan content"
    )
    expected = hashlib.sha256(hand_written.encode("utf-8")).hexdigest()
    assert plan.sha256() == expected


# ------------------------------------------------------- digest field coverage

def _leaf_paths(value: Any, prefix: str = "") -> set[str]:
    """Enumerate canonical leaf paths, normalizing list indices and identity keys."""
    paths: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else key
            if prefix == "strategy_identity":
                paths.add("strategy_identity.*")
            else:
                paths |= _leaf_paths(item, child)
        return paths
    if isinstance(value, list):
        for item in value:
            paths |= _leaf_paths(item, f"{prefix}[]")
        if not value:
            paths.add(f"{prefix}[]")
        return paths
    paths.add(prefix)
    return paths


def test_declared_digest_fields_are_exactly_the_digested_leaves() -> None:
    """The published field list is the real field list — enumerated, not sampled."""
    payload = build().canonical()
    leaves = _leaf_paths(payload)
    # An empty list still contributes its path (evaluation.paths[].horizons can be empty).
    declared = set(ResearchPlan.digest_fields())
    assert leaves == declared, (
        f"digest field list drifted: only-in-payload={sorted(leaves - declared)} "
        f"only-declared={sorted(declared - leaves)}"
    )


def _mutate(payload: Any, path: list[str | int]) -> Any:
    """Return a deep copy with the value at ``path`` changed."""
    mutated = copy.deepcopy(payload)
    node: Any = mutated
    for step in path[:-1]:
        node = node[step]
    last = path[-1]
    current = node[last]
    if isinstance(current, bool):
        node[last] = not current
    elif isinstance(current, int):
        node[last] = current + 1
    elif isinstance(current, str):
        node[last] = current[:-1] + ("0" if current[-1] != "0" else "1")
    elif current is None:
        node[last] = "2024-01-03"
    elif isinstance(current, list):
        node[last] = [*current, "mutated"]
    else:
        node[last] = "mutated"
    return mutated


def _concrete_paths(value: Any, prefix: tuple[str | int, ...] = ()) -> list[tuple[str | int, ...]]:
    out: list[tuple[str | int, ...]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            out.extend(_concrete_paths(item, (*prefix, key)))
        return out
    if isinstance(value, list):
        for index, item in enumerate(value):
            out.extend(_concrete_paths(item, (*prefix, index)))
        return out
    out.append(prefix)
    return out


def test_varying_every_digested_field_changes_the_hash() -> None:
    """Mechanical completeness check: one mutation per leaf, digest must move."""
    baseline = build()
    payload = baseline.canonical()
    baseline_hash = baseline.sha256()
    leaves = _concrete_paths(payload)
    assert len(leaves) >= 40, f"expected a rich plan, enumerated {len(leaves)} leaves"
    unchanged = []
    for path in leaves:
        mutated_payload = _mutate(payload, list(path))
        try:
            mutated = ResearchPlan.from_mapping(mutated_payload)
        except ResearchPlanError:
            continue  # the mutation is itself rejected: the field is guarded
        if mutated.sha256() == baseline_hash:
            unchanged.append(".".join(str(step) for step in path))
    assert unchanged == [], f"digest did not change for field(s): {unchanged}"


# ------------------------------------------------------------ fail-closed rules

def test_unknown_field_is_rejected_at_every_level() -> None:
    with pytest.raises(UnknownFieldError, match="research_plan"):
        build(notes="not part of the contract")
    payload = plan_mapping()
    payload["universe"]["survivorship_free"] = True
    with pytest.raises(UnknownFieldError, match="universe"):
        ResearchPlan.from_mapping(payload)
    payload = plan_mapping()
    payload["comparison"]["controlled_variables"][0]["tolerance"] = 0.01
    with pytest.raises(UnknownFieldError, match="controlled_variables"):
        ResearchPlan.from_mapping(payload)


def test_schema_version_must_be_present_and_supported() -> None:
    payload = plan_mapping()
    del payload["schema_version"]
    with pytest.raises(SchemaVersionError, match="required"):
        ResearchPlan.from_mapping(payload)
    with pytest.raises(SchemaVersionError, match="not supported"):
        build(schema_version="2")
    with pytest.raises(SchemaVersionError, match="must be a string"):
        build(schema_version=1)


def test_non_finite_numbers_are_rejected() -> None:
    payload = plan_mapping()
    payload["comparison"]["controlled_variables"][0]["allowed_values"] = [5, float("nan")]
    with pytest.raises(ResearchPlanError, match="non-finite"):
        ResearchPlan.from_mapping(payload)
    payload = plan_mapping()
    payload["comparison"]["controlled_variables"][0]["allowed_values"] = [5, float("inf")]
    with pytest.raises(ResearchPlanError, match="non-finite"):
        ResearchPlan.from_mapping(payload)


def test_integer_fields_reject_a_float_spelling() -> None:
    """``5`` and ``5.0`` are not the same declared value."""
    payload = plan_mapping()
    payload["features"][0]["period"] = 5.0
    with pytest.raises(ResearchPlanError, match="must be an integer"):
        ResearchPlan.from_mapping(payload)
    payload = plan_mapping()
    payload["date_scope"]["warmup_days"] = 130.0
    with pytest.raises(ResearchPlanError, match="must be an integer"):
        ResearchPlan.from_mapping(payload)


def test_null_and_omitted_are_not_confused() -> None:
    """One declared bound and one omitted bound is a contradiction, not a default."""
    payload = plan_mapping()
    payload["date_scope"]["observation_start"] = None
    with pytest.raises(ResearchPlanError, match="declared together"):
        ResearchPlan.from_mapping(payload)

    both_omitted = plan_mapping()
    del both_omitted["date_scope"]["observation_start"]
    del both_omitted["date_scope"]["observation_end"]
    plan = ResearchPlan.from_mapping(both_omitted)
    assert plan.date_scope.observation_start is None
    assert "date_scope.observation window is not declared" in plan.identity_gaps()
    assert not plan.is_complete()

    both_declared = build()
    assert both_declared.date_scope.observation_start is not None
    assert both_declared.is_complete()


def test_defaults_apply_only_where_declared() -> None:
    """temporal_semantics has a declared default; a required field has none."""
    payload = plan_mapping()
    del payload["universe"]["temporal_semantics"]
    assert ResearchPlan.from_mapping(payload).universe.temporal_semantics == "valid_time"

    payload = plan_mapping()
    del payload["date_scope"]["maturity_horizons"]
    with pytest.raises(KeyError):
        ResearchPlan.from_mapping(payload)
    payload = plan_mapping()
    del payload["market_data"]
    with pytest.raises(ResearchPlanError, match="market_data is required"):
        ResearchPlan.from_mapping(payload)


def test_semantic_contradictions_are_rejected() -> None:
    with pytest.raises(ResearchPlanError, match="before signal_start"):
        build(date_scope={**plan_mapping()["date_scope"],
                          "signal_start": "2024-06-28", "signal_end": "2024-01-02"})
    with pytest.raises(ResearchPlanError, match="leak the training period"):
        build(validation={**plan_mapping()["validation"], "verification_start": "2023-06-01"})
    with pytest.raises(ResearchPlanError, match="leak verification"):
        build(validation={**plan_mapping()["validation"], "holdout_start": "2024-06-01"})
    with pytest.raises(ResearchPlanError, match="more than once"):
        build(evaluation={"paths": [plan_mapping()["evaluation"]["paths"][0]] * 2})
    with pytest.raises(ResearchPlanError, match="does not declare"):
        build(features=[{**plan_mapping()["features"][0],
                         "input_products": ["market.daily_bar"]}])


def test_controlled_variable_must_have_a_closed_domain() -> None:
    payload = plan_mapping()
    payload["comparison"]["controlled_variables"][0]["allowed_values"] = []
    with pytest.raises(ResearchPlanError, match="non-empty"):
        ResearchPlan.from_mapping(payload)
    payload = plan_mapping()
    payload["comparison"]["controlled_variables"].append(
        {"name": "period", "field_path": "features[].formula_version", "allowed_values": ["zscore-v2"]}
    )
    with pytest.raises(ResearchPlanError, match="duplicate names"):
        ResearchPlan.from_mapping(payload)


# ------------------------------------------------------------- legacy handling

def test_legacy_scope_is_classified_and_never_rewritten() -> None:
    assert classify_research_scope(None) == "ABSENT"
    assert classify_research_scope({}) == "ABSENT"
    legacy = {"window": {"start": "2024-01-02"}, "fixed": ["universe"], "note": "free form"}
    assert classify_research_scope(legacy) == "FREE_FORM"
    assert research_plan_from_scope(legacy) is None
    versioned = {"research_plan": plan_mapping()}
    assert classify_research_scope(versioned) == "PLAN_V1"
    assert research_plan_from_scope(versioned) is not None
    stale = {"research_plan": {**plan_mapping(), "schema_version": "99"}}
    assert classify_research_scope(stale) == "FREE_FORM"

    frozen_before = copy.deepcopy(legacy)
    plan = build()
    embedded = embed_plan_in_scope(legacy, plan)
    assert legacy == frozen_before, "the stored legacy scope must not be mutated"
    assert embedded["legacy"] == frozen_before, "legacy content is preserved verbatim"
    assert embedded["research_plan"] == json.loads(plan.canonical_json())
    assert classify_research_scope(embedded) == "PLAN_V1"


def test_resolve_plan_reports_identity_completeness() -> None:
    plan, completeness = resolve_plan(experiment_scope=None)
    assert plan is None and completeness == IDENTITY_INCOMPLETE_NO_EXPERIMENT

    plan, completeness = resolve_plan(experiment_scope={"window": "2024"})
    assert plan is None and completeness == IDENTITY_INCOMPLETE_LEGACY_SCOPE

    incomplete = plan_mapping()
    del incomplete["research_policy"]
    plan, completeness = resolve_plan(experiment_scope={"research_plan": incomplete})
    assert plan is not None
    assert completeness == IDENTITY_INCOMPLETE_MISSING_FIELDS
    assert any("research_policy" in gap for gap in plan.identity_gaps())

    plan, completeness = resolve_plan(experiment_scope={"research_plan": plan_mapping()})
    assert completeness == IDENTITY_COMPLETE and plan.is_complete()


def test_resolve_plan_refuses_a_contradicting_override() -> None:
    scope = {"research_plan": plan_mapping()}
    with pytest.raises(ResearchPlanError, match="contradicts the declared plan window"):
        resolve_plan(experiment_scope=scope,
                     run_overrides={"observation_end": "2025-01-01"})
    with pytest.raises(ResearchPlanError, match="contradicts the declared plan value"):
        resolve_plan(experiment_scope=scope,
                     run_overrides={"strategy_identity": {"code_sha": "f" * 40}})
    with pytest.raises(UnknownFieldError, match="run_overrides"):
        resolve_plan(experiment_scope=scope, run_overrides={"universe": "other"})

    resolved, completeness = resolve_plan(
        experiment_scope=scope,
        run_overrides={"strategy_identity": {"artifact_sha256": "9" * 64}},
    )
    assert completeness == IDENTITY_COMPLETE
    assert resolved.strategy_identity["artifact_sha256"] == "9" * 64


def test_canonical_json_rejects_nan_even_outside_the_plan() -> None:
    with pytest.raises(ValueError):
        canonical_json({"x": math.nan})
