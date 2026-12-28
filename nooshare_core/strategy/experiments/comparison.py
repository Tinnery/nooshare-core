"""Experiment comparison contract (R2.3 / R2.4 / D8).

One validator, two call sites: before a run is executed (preflight refuses a
Variant that changes anything it did not declare) and before results are
compared (a comparison group is formed only from runs the contract accepts).

The four states are the only vocabulary this module emits:

``COMPARABLE``          common conditions agree and every difference is declared
``NOT_COMPARABLE``      a forbidden difference exists (reported field by field)
``INCOMPLETE_EVIDENCE`` identity or input evidence is insufficient (legacy runs)
``BLOCKED``             data the comparison itself needs is missing

Precedence is ``BLOCKED`` > ``INCOMPLETE_EVIDENCE`` > ``NOT_COMPARABLE`` >
``COMPARABLE``: a comparison that cannot be attempted is not "incomplete", and
insufficient identity is not a verdict about the research question.

Input identities are classified rather than compared wholesale (Design Phase 2
§R2.3): common raw inputs must be equal, derived inputs may differ only where a
declared controlled variable explains the difference, a run's own output
identity is never a common condition, and each evaluation path keeps its own
input identity. Signal Evaluation and Portfolio Backtest are separate
comparison groups and never substitute for one another.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_COMPLETE,
    ResearchPlan,
    canonical_json,
)

SIGNAL_EVALUATION = "signal_evaluation"
PORTFOLIO_BACKTEST = "portfolio_backtest"
EVALUATION_PATHS = (SIGNAL_EVALUATION, PORTFOLIO_BACKTEST)


class ComparisonStatus(str, Enum):
    """The only four verdicts a comparison may produce."""

    COMPARABLE = "COMPARABLE"
    NOT_COMPARABLE = "NOT_COMPARABLE"
    INCOMPLETE_EVIDENCE = "INCOMPLETE_EVIDENCE"
    BLOCKED = "BLOCKED"


class InputIdentityClass(str, Enum):
    """How an input identity participates in a comparison (Design §R2.3)."""

    COMMON_RAW = "common_raw_input"
    CONTROLLED_DERIVED = "controlled_derived_input"
    RUN_OUTPUT = "run_output"
    PATH_INPUT = "evaluation_path_input"


@dataclass(frozen=True)
class DerivedInput:
    """A derived input whose identity may legitimately differ between Variants.

    ``variable`` names the controlled variable that produces it and ``value`` is
    the value this run used, so a difference can be *explained* instead of
    merely tolerated.
    """

    product: str
    variable: str
    value: Any
    identity: str


@dataclass(frozen=True)
class FieldDifference:
    """One located difference, in the report format Design §R2.4 requires."""

    field_path: str
    baseline: Any
    actual: Any
    controlled: bool
    reason: str
    allowed: bool
    identity_class: str = InputIdentityClass.COMMON_RAW.value

    def report(self) -> dict[str, Any]:
        return {
            "field": self.field_path,
            "baseline_value": self.baseline,
            "actual_value": self.actual,
            "is_controlled_variable": self.controlled,
            "reason": self.reason,
            "allowed": self.allowed,
            "identity_class": self.identity_class,
        }


@dataclass(frozen=True)
class RunEvidence:
    """Everything a comparison is allowed to know about one run.

    Built from persisted rows (see ``experiments/identity.py``), never from
    in-memory objects that were not written: a comparison over unpersisted
    state proves nothing about the published result.
    """

    strategy_run_id: str
    experiment_id: str | None
    variant_id: str | None
    plan: ResearchPlan | None
    plan_sha256: str | None
    identity_completeness: str
    plugin_id: str | None = None
    plugin_version: str | None = None
    code_sha: str | None = None
    universe_dataset_id: str | None = None
    universe_content_hash: str | None = None
    common_inputs: Mapping[str, str] = field(default_factory=dict)
    derived_inputs: tuple[DerivedInput, ...] = ()
    output_identity: str | None = None
    path_config_sha256: Mapping[str, str] = field(default_factory=dict)
    available_paths: tuple[str, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    #: The run's ACTUAL normalized Variant parameters (``strategy_lab.strategy_run.params``).
    #: A controlled variable's value is read from here, never inferred from the plan's
    #: own reference field: the plan states what may vary, the run states what did.
    variant_params: Mapping[str, Any] | None = None
    #: Evaluation paths that have a real persisted result row whose configuration
    #: identity was read from that row. A path declared only in ``result_summary``
    #: is not evidence and must not appear here. ``None`` means the caller did not
    #: examine persisted records (hand-built evidence); the production readback in
    #: ``identity.run_evidence_from_db`` always sets an explicit tuple.
    persisted_path_configs: tuple[str, ...] | None = None

    def path_config(self, path: str) -> str | None:
        return self.path_config_sha256.get(path)


@dataclass(frozen=True)
class ComparisonVerdict:
    """A verdict plus the located reasons behind it."""

    status: ComparisonStatus
    path: str | None
    differences: tuple[FieldDifference, ...] = ()
    incomplete_reasons: tuple[str, ...] = ()
    blocked_reasons: tuple[str, ...] = ()
    baseline_run_id: str | None = None
    candidate_run_id: str | None = None

    @property
    def allowed_into_comparison(self) -> bool:
        return self.status is ComparisonStatus.COMPARABLE

    def report(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "path": self.path,
            "baseline_run_id": self.baseline_run_id,
            "candidate_run_id": self.candidate_run_id,
            "allowed_into_comparison": self.allowed_into_comparison,
            "differences": [item.report() for item in self.differences],
            "incomplete_reasons": list(self.incomplete_reasons),
            "blocked_reasons": list(self.blocked_reasons),
        }


@dataclass(frozen=True)
class ComparisonGroup:
    """A set of runs that may be ranked together, and everything kept out of it."""

    path: str
    comparable: tuple[str, ...]
    excluded: tuple[tuple[str, ComparisonVerdict], ...]

    def report(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "comparable_runs": list(self.comparable),
            "excluded": [
                {"strategy_run_id": run_id, "verdict": verdict.report()}
                for run_id, verdict in self.excluded
            ],
        }


def _walk(left: Any, right: Any, prefix: str, out: list[tuple[str, Any, Any]]) -> None:
    """Locate every leaf difference between two canonical plan payloads."""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        for key in sorted(set(left) | set(right)):
            _walk(left.get(key), right.get(key), f"{prefix}.{key}" if prefix else key, out)
        return
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            out.append((prefix, list(left), list(right)))
            return
        for index, (item_left, item_right) in enumerate(zip(left, right)):
            _walk(item_left, item_right, f"{prefix}[{index}]", out)
        return
    if canonical_json(left) != canonical_json(right):
        out.append((prefix, left, right))


def _controlled_prefixes(plan: ResearchPlan) -> dict[str, str]:
    """Map a declared ``field_path`` to the variable name that controls it.

    A declaration may address a repeated element (``features[].period``) or a
    concrete index; both are matched against located leaf paths.
    """
    mapping: dict[str, str] = {}
    for variable in plan.comparison.controlled_variables:
        mapping[variable.field_path] = variable.name
    return mapping


def _is_controlled_path(field_path: str, declared: Mapping[str, str]) -> str | None:
    """Return the controlling variable name for a located leaf path, if any."""
    if field_path in declared:
        return declared[field_path]
    # `features[].period` must match `features[0].period`, `features[1].period`, …
    for declared_path, name in declared.items():
        if "[]" not in declared_path:
            continue
        head, _, tail = declared_path.partition("[]")
        if field_path.startswith(head + "[") and field_path.endswith(tail):
            middle = field_path[len(head) + 1: field_path.rindex("]")]
            if middle.isdigit():
                return name
    return None


def _incomplete_reasons(
    evidence: RunEvidence, path: str | None, *, require_input_identities: bool = True
) -> tuple[str, ...]:
    reasons = list(evidence.missing_evidence)
    if evidence.plan is None:
        reasons.append("no resolved ResearchPlan is stored for this run")
    if evidence.plan_sha256 is None:
        reasons.append("no ResearchPlan hash is stored for this run")
    if evidence.universe_dataset_id is None or evidence.universe_content_hash is None:
        reasons.append("universe dataset identity is not recorded")
    if evidence.identity_completeness != IDENTITY_COMPLETE:
        reasons.append(
            f"run identity completeness is {evidence.identity_completeness}"
        )
    if require_input_identities:
        # Only a persisted run can carry these: the pre-run stage validates the
        # declared conditions, not identities that do not exist yet.
        if evidence.code_sha is None:
            reasons.append("strategy code SHA is not recorded")
        if not evidence.common_inputs:
            reasons.append("no common raw input identity is recorded")
        if path is not None and evidence.path_config(path) is None:
            reasons.append(f"{path} configuration identity is not recorded")
    return tuple(dict.fromkeys(reasons))


def _blocked_reasons(evidence: RunEvidence, path: str | None) -> tuple[str, ...]:
    if path is None:
        return ()
    if path not in EVALUATION_PATHS:
        return (f"unknown evaluation path {path!r}; expected one of {EVALUATION_PATHS}",)
    if path not in evidence.available_paths:
        return (
            f"{path} has no result for run {evidence.strategy_run_id!r}; "
            "the other evaluation path cannot substitute for it",
        )
    return ()


def validate_run_against_plan(
    plan: ResearchPlan,
    evidence: RunEvidence,
    *,
    path: str | None = None,
    require_input_identities: bool = True,
) -> ComparisonVerdict:
    """Run preflight: does this run honour the plan it claims to belong to?

    Refuses (never warns) a run whose Variant changed something the plan does
    not declare, whose declared controlled value is outside its allowed domain,
    or whose recorded identities contradict the plan.
    """
    blocked = _blocked_reasons(evidence, path)
    incomplete = _incomplete_reasons(
        evidence, path, require_input_identities=require_input_identities
    )
    if blocked:
        return ComparisonVerdict(ComparisonStatus.BLOCKED, path,
                                 blocked_reasons=blocked,
                                 candidate_run_id=evidence.strategy_run_id)
    if incomplete:
        return ComparisonVerdict(ComparisonStatus.INCOMPLETE_EVIDENCE, path,
                                 incomplete_reasons=incomplete,
                                 candidate_run_id=evidence.strategy_run_id)

    differences: list[FieldDifference] = []
    declared = _controlled_prefixes(plan)

    stored_hash = evidence.plan_sha256
    recomputed = plan.sha256()
    if stored_hash is not None and stored_hash != recomputed:
        differences.append(FieldDifference(
            field_path="research_plan_sha256",
            baseline=recomputed,
            actual=stored_hash,
            controlled=False,
            reason="the stored plan hash does not match the plan this run claims",
            allowed=False,
        ))

    if evidence.universe_dataset_id is not None and (
        evidence.universe_dataset_id != plan.universe.dataset_id
    ):
        differences.append(FieldDifference(
            field_path="universe.dataset_id",
            baseline=plan.universe.dataset_id,
            actual=evidence.universe_dataset_id,
            controlled=_is_controlled_path("universe.dataset_id", declared) is not None,
            reason="the run consumed a different Universe Dataset than the plan freezes",
            allowed=False,
        ))
    if evidence.universe_content_hash is not None and (
        evidence.universe_content_hash != plan.universe.content_hash
    ):
        differences.append(FieldDifference(
            field_path="universe.content_hash",
            baseline=plan.universe.content_hash,
            actual=evidence.universe_content_hash,
            controlled=_is_controlled_path("universe.content_hash", declared) is not None,
            reason="universe membership differs from the plan's frozen content hash",
            allowed=False,
        ))

    identity = plan.strategy_identity
    if evidence.plugin_id is not None and identity.get("plugin_id") not in (None, evidence.plugin_id):
        differences.append(FieldDifference(
            field_path="strategy_identity.plugin_id",
            baseline=identity.get("plugin_id"),
            actual=evidence.plugin_id,
            controlled=_is_controlled_path("strategy_identity.plugin_id", declared) is not None,
            reason="the run used a Plugin the plan does not declare",
            allowed=False,
        ))
    if evidence.plugin_version is not None and identity.get("plugin_version") not in (None, evidence.plugin_version):
        differences.append(FieldDifference(
            field_path="strategy_identity.plugin_version",
            baseline=identity.get("plugin_version"),
            actual=evidence.plugin_version,
            controlled=_is_controlled_path("strategy_identity.plugin_version", declared) is not None,
            reason="the run used a Plugin version the plan does not declare",
            allowed=False,
        ))
    if evidence.code_sha is not None and identity.get("code_sha") not in (None, evidence.code_sha):
        differences.append(FieldDifference(
            field_path="strategy_identity.code_sha",
            baseline=identity.get("code_sha"),
            actual=evidence.code_sha,
            controlled=_is_controlled_path("strategy_identity.code_sha", declared) is not None,
            reason="the run was produced by code the plan does not declare",
            allowed=False,
        ))

    for product, plan_identity in _plan_common_inputs(plan).items():
        actual = evidence.common_inputs.get(product)
        if actual is None:
            differences.append(FieldDifference(
                field_path=f"market_data[{product}].identity",
                baseline=plan_identity,
                actual=None,
                controlled=False,
                reason="the run did not record an identity for a plan-declared raw input",
                allowed=False,
            ))
        elif actual != plan_identity:
            differences.append(FieldDifference(
                field_path=f"market_data[{product}].identity",
                baseline=plan_identity,
                actual=actual,
                controlled=_is_controlled_path(f"market_data[{product}].identity", declared) is not None,
                reason="a common raw input differs from the identity the plan freezes",
                allowed=False,
            ))

    for derived in evidence.derived_inputs:
        variable = plan.controlled_variable(derived.variable)
        if variable is None:
            differences.append(FieldDifference(
                field_path=f"derived_input[{derived.product}].variable",
                baseline=None,
                actual=derived.variable,
                controlled=False,
                reason=(
                    f"derived input {derived.product!r} varies on {derived.variable!r}, "
                    "which the plan does not declare as a controlled variable"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        if not variable.permits(derived.value):
            differences.append(FieldDifference(
                field_path=variable.field_path,
                baseline=list(variable.allowed_values),
                actual=derived.value,
                controlled=True,
                reason=(
                    f"controlled variable {variable.name!r} took {derived.value!r}, "
                    "which is outside its declared allowed values"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))

    forbidden = tuple(item for item in differences if not item.allowed)
    if forbidden:
        return ComparisonVerdict(ComparisonStatus.NOT_COMPARABLE, path,
                                 differences=tuple(differences),
                                 candidate_run_id=evidence.strategy_run_id)
    return ComparisonVerdict(ComparisonStatus.COMPARABLE, path,
                             differences=tuple(differences),
                             candidate_run_id=evidence.strategy_run_id)


def _plan_common_inputs(plan: ResearchPlan) -> dict[str, str]:
    """The plan's raw research inputs, keyed by product name."""
    return {item.product: item.identity for item in plan.market_data}


def classify_input_identities(
    plan: ResearchPlan | None,
    fingerprints: Iterable[Mapping[str, Any]],
    *,
    actual_values: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], tuple[DerivedInput, ...]]:
    """Split persisted input fingerprints into common-raw and controlled-derived.

    One implementation, used both before publication and when reading a run back,
    so the two call sites cannot drift into different classifications.

    A feature fingerprint is a *derived* input only when the plan declares a
    controlled variable over feature fields; its value is taken from
    ``actual_values`` (the run's real Variant parameters / FeatureRequest), never
    from the plan's own reference value. Each feature contract is mapped through
    its declared ``input_products``; when one product backs several contracts the
    fingerprint cannot be attributed to a single contract and the value is left
    unknown, which downstream reads as insufficient evidence rather than a guess.
    """
    common: dict[str, str] = {}
    derived: list[DerivedInput] = []
    if plan is None:
        for item in fingerprints:
            product, identity = _fingerprint_identity(item)
            if product and identity:
                common[product] = identity
        return common, ()

    values = dict(actual_values or {})
    # product -> (feature name, controlled variable name or None)
    attribution: dict[str, tuple[str, str | None]] = {}
    ambiguous: set[str] = set()
    for feature in plan.features:
        product = feature.product
        if product in attribution:
            ambiguous.add(product)
        variable = _controlled_variable_for_feature(plan, feature)
        attribution[product] = (feature.name, None if variable is None else variable.name)
    for item in fingerprints:
        product, identity = _fingerprint_identity(item)
        if not product or not identity:
            continue
        kind = item.get("kind")
        entry = attribution.get(product)
        if kind == "feature" and entry is not None and entry[1] is not None:
            name = entry[1]
            if product in ambiguous:
                value: Any = None  # one product, several feature contracts: unattributable
            else:
                value = values.get(name)
                if value is None:
                    value = _feature_reference_value(plan, name)
            derived.append(DerivedInput(product=product, variable=name, value=value,
                                        identity=identity))
            continue
        common[product] = identity
    return common, tuple(derived)


def _fingerprint_identity(item: Any) -> tuple[str | None, str | None]:
    if not isinstance(item, Mapping):
        return None, None
    product = item.get("source_product")
    identity = item.get("content_hash")
    if not isinstance(product, str) or not product:
        return None, None
    if not isinstance(identity, str) or not identity:
        return None, None
    return product, identity


def _controlled_variable_for_feature(plan: ResearchPlan, feature):
    """The declared controlled variable that governs this feature contract, if any."""
    for variable in plan.comparison.controlled_variables:
        head, _, tail = variable.field_path.partition("[]")
        if head != "features":
            continue
        field_name = tail.lstrip(".")
        if not field_name or hasattr(feature, field_name):
            return variable
    return None


def _feature_reference_value(plan: ResearchPlan, variable_name: str) -> Any:
    """The plan's own reference value, used only to report a mismatch.

    It is never presented as what the run consumed: when the run's actual value
    is unknown the caller records ``None`` and the comparison reports insufficient
    evidence instead of adopting the plan's number.
    """
    for feature in plan.features:
        if hasattr(feature, variable_name):
            return getattr(feature, variable_name)
    return None


def compare_runs(
    baseline: RunEvidence,
    candidate: RunEvidence,
    *,
    path: str | None = None,
) -> ComparisonVerdict:
    """Comparison preflight between two persisted runs, for one evaluation path.

    Both operands are evaluated explicitly — neither side is substituted for the
    other, and a path that one side lacks blocks the comparison instead of
    falling back to the other path's result.
    """
    if path is not None and path not in EVALUATION_PATHS:
        return ComparisonVerdict(
            ComparisonStatus.BLOCKED, path,
            blocked_reasons=(
                f"unknown evaluation path {path!r}; expected one of {EVALUATION_PATHS}",
            ),
            baseline_run_id=baseline.strategy_run_id,
            candidate_run_id=candidate.strategy_run_id,
        )

    blocked = _blocked_reasons(baseline, path) + _blocked_reasons(candidate, path)
    if blocked:
        return ComparisonVerdict(ComparisonStatus.BLOCKED, path, blocked_reasons=blocked,
                                 baseline_run_id=baseline.strategy_run_id,
                                 candidate_run_id=candidate.strategy_run_id)

    # Mandatory per-run verification: COMPARABLE must mean "each run conforms to
    # its own contract" AND "the pair differs only as declared". Comparing two runs
    # that agree with each other while both violate the plan is not a comparison.
    conformance: list[FieldDifference] = []
    per_run_incomplete: list[str] = []
    for side in (baseline, candidate):
        verdict = _verify_one_side(side, path)
        conformance.extend(verdict.differences)
        per_run_incomplete.extend(verdict.incomplete_reasons)

    incomplete = tuple(dict.fromkeys(
        list(per_run_incomplete)
        + list(_incomplete_reasons(baseline, path))
        + list(_incomplete_reasons(candidate, path))
    ))
    if incomplete:
        return ComparisonVerdict(ComparisonStatus.INCOMPLETE_EVIDENCE, path,
                                 incomplete_reasons=tuple(dict.fromkeys(incomplete)),
                                 baseline_run_id=baseline.strategy_run_id,
                                 candidate_run_id=candidate.strategy_run_id)

    assert baseline.plan is not None and candidate.plan is not None  # guarded above
    differences: list[FieldDifference] = []

    if baseline.experiment_id != candidate.experiment_id:
        differences.append(FieldDifference(
            field_path="experiment_id",
            baseline=baseline.experiment_id,
            actual=candidate.experiment_id,
            controlled=False,
            reason="runs belong to different Experiments; they share no common conditions",
            allowed=False,
        ))

    declared = _controlled_prefixes(baseline.plan)

    # Evidence-level identities are compared directly: two runs can carry plans
    # that agree while the facts they consumed do not, and Design §R2.4 requires
    # Universe Dataset and Strategy Code / Plugin Identity to be validated.
    for field_path, left, right in (
        ("universe.dataset_id", baseline.universe_dataset_id, candidate.universe_dataset_id),
        ("universe.content_hash", baseline.universe_content_hash, candidate.universe_content_hash),
        ("strategy_identity.code_sha", baseline.code_sha, candidate.code_sha),
        ("strategy_identity.plugin_id", baseline.plugin_id, candidate.plugin_id),
        ("strategy_identity.plugin_version", baseline.plugin_version, candidate.plugin_version),
    ):
        if canonical_json(left) == canonical_json(right):
            continue
        controlled = _is_controlled_path(field_path, declared) is not None
        differences.append(FieldDifference(
            field_path=field_path,
            baseline=left,
            actual=right,
            controlled=controlled,
            reason=(
                "the two runs consumed a different identity for a common condition"
                if not controlled else
                "identity differs on a declared controlled variable"
            ),
            allowed=controlled,
        ))

    for field_path, left, right in _plan_differences(baseline.plan, candidate.plan):
        variable = _is_controlled_path(field_path, declared)
        if variable is None:
            differences.append(FieldDifference(
                field_path=field_path,
                baseline=left,
                actual=right,
                controlled=False,
                reason="a common condition differs between the two runs",
                allowed=False,
            ))
            continue
        # A declared controlled variable addresses a derived input identity.
        identity_class = (InputIdentityClass.CONTROLLED_DERIVED.value
                          if "features" in field_path or "market_data" in field_path
                          else InputIdentityClass.COMMON_RAW.value)
        allowed = baseline.plan.controlled_variable(variable)
        permitted = allowed is not None and allowed.permits(right)
        differences.append(FieldDifference(
            field_path=field_path,
            baseline=left,
            actual=right,
            controlled=True,
            reason=(
                f"declared controlled variable {variable!r} varies"
                if permitted else
                f"controlled variable {variable!r} took a value outside its allowed domain"
            ),
            allowed=permitted,
            identity_class=identity_class,
        ))

    for product in sorted(set(baseline.common_inputs) | set(candidate.common_inputs)):
        left = baseline.common_inputs.get(product)
        right = candidate.common_inputs.get(product)
        if canonical_json(left) == canonical_json(right):
            continue
        variable = _is_controlled_path(f"market_data[{product}].identity", declared)
        differences.append(FieldDifference(
            field_path=f"market_data[{product}].identity",
            baseline=left,
            actual=right,
            controlled=variable is not None,
            reason=(
                "a common raw input identity differs"
                if variable is None else
                f"raw input identity differs on declared variable {variable!r}"
            ),
            allowed=variable is not None,
            identity_class=(InputIdentityClass.COMMON_RAW.value if variable is None
                            else InputIdentityClass.CONTROLLED_DERIVED.value),
        ))

    differences.extend(_compare_derived_inputs(baseline, candidate, declared, baseline.plan))

    if path is not None:
        left_config = baseline.path_config(path)
        right_config = candidate.path_config(path)
        if canonical_json(left_config) != canonical_json(right_config):
            differences.append(FieldDifference(
                field_path=f"evaluation.{path}.config_sha256",
                baseline=left_config,
                actual=right_config,
                controlled=_is_controlled_path(f"evaluation.{path}.config_sha256", declared) is not None,
                reason=(
                    f"{path} configuration differs; runs with different {path} "
                    "configurations are not one comparison group"
                ),
                allowed=False,
                identity_class=InputIdentityClass.PATH_INPUT.value,
            ))
        other = (PORTFOLIO_BACKTEST if path == SIGNAL_EVALUATION else SIGNAL_EVALUATION)
        if canonical_json(baseline.path_config(other)) != canonical_json(candidate.path_config(other)):
            # Explicitly tolerated: the other path's configuration is not a
            # common condition of this path's comparison group.
            differences.append(FieldDifference(
                field_path=f"evaluation.{other}.config_sha256",
                baseline=baseline.path_config(other),
                actual=candidate.path_config(other),
                controlled=False,
                reason=(
                    f"the {other} configuration differs, which does not affect the "
                    f"{path} comparison group"
                ),
                allowed=True,
                identity_class=InputIdentityClass.PATH_INPUT.value,
            ))

    if canonical_json(baseline.output_identity) != canonical_json(candidate.output_identity):
        differences.append(FieldDifference(
            field_path="signal_dataset.content_hash",
            baseline=baseline.output_identity,
            actual=candidate.output_identity,
            controlled=False,
            reason=(
                "each StrategyRun has its own output identity; this is expected and "
                "is never a common condition"
            ),
            allowed=True,
            identity_class=InputIdentityClass.RUN_OUTPUT.value,
        ))

    all_differences = tuple(conformance) + tuple(differences)
    forbidden = tuple(item for item in all_differences if not item.allowed)
    status = ComparisonStatus.NOT_COMPARABLE if forbidden else ComparisonStatus.COMPARABLE
    return ComparisonVerdict(status, path, differences=all_differences,
                             baseline_run_id=baseline.strategy_run_id,
                             candidate_run_id=candidate.strategy_run_id)


def _verify_one_side(evidence: RunEvidence, path: str | None) -> ComparisonVerdict:
    """Verify one run against its OWN plan before it is compared with anything.

    Three obligations, each located in the report with the offending run id:
    the stored plan hash must equal the hash recomputed from the stored plan
    content; the run must satisfy the plan it claims (universe, plugin/code
    identity, raw input identities, controlled-variable domain); and the
    evaluation path being compared must have a persisted record whose
    configuration identity was actually read back.
    """
    run_id = evidence.strategy_run_id
    if evidence.plan is None:
        return ComparisonVerdict(
            ComparisonStatus.INCOMPLETE_EVIDENCE, path,
            incomplete_reasons=(f"{run_id}: no resolved ResearchPlan to verify against",),
            candidate_run_id=run_id)

    differences: list[FieldDifference] = []
    if evidence.plan_sha256 is not None and evidence.plan_sha256 != evidence.plan.sha256():
        differences.append(FieldDifference(
            field_path="research_plan_sha256",
            baseline=evidence.plan.sha256(),
            actual=evidence.plan_sha256,
            controlled=False,
            reason=(f"{run_id}: the stored plan hash does not match the hash recomputed "
                    "from the stored plan content"),
            allowed=False,
        ))

    conformance = validate_run_against_plan(
        evidence.plan, evidence, path=None,
        require_input_identities=bool(evidence.common_inputs),
    )
    for item in conformance.differences:
        differences.append(FieldDifference(
            field_path=item.field_path,
            baseline=item.baseline,
            actual=item.actual,
            controlled=item.controlled,
            reason=f"{run_id}: {item.reason}",
            allowed=item.allowed,
            identity_class=item.identity_class,
        ))

    incomplete: list[str] = []
    if path is not None and evidence.persisted_path_configs is not None:
        if path not in evidence.persisted_path_configs:
            incomplete.append(
                f"{run_id}: no persisted {path} record was read back, so its "
                "configuration identity is unknown (a summary field is not evidence)"
            )
    status = (ComparisonStatus.NOT_COMPARABLE
              if any(not item.allowed for item in differences)
              else ComparisonStatus.COMPARABLE)
    return ComparisonVerdict(status, path, differences=tuple(differences),
                             incomplete_reasons=tuple(incomplete),
                             candidate_run_id=run_id)


def _plan_differences(left: ResearchPlan, right: ResearchPlan) -> list[tuple[str, Any, Any]]:
    out: list[tuple[str, Any, Any]] = []
    _walk(left.canonical(), right.canonical(), "", out)
    return out


def _compare_derived_inputs(
    baseline: RunEvidence,
    candidate: RunEvidence,
    declared: Mapping[str, str],
    plan: ResearchPlan,
) -> list[FieldDifference]:
    """Explain derived-input differences by the controlled variable that produced them."""
    differences: list[FieldDifference] = []
    left = {(item.product, item.variable): item for item in baseline.derived_inputs}
    right = {(item.product, item.variable): item for item in candidate.derived_inputs}
    for key in sorted(set(left) | set(right), key=lambda item: canonical_json(list(item))):
        product, variable = key
        item_left, item_right = left.get(key), right.get(key)
        if item_left is None or item_right is None:
            differences.append(FieldDifference(
                field_path=f"derived_input[{product}].presence",
                baseline=None if item_left is None else item_left.identity,
                actual=None if item_right is None else item_right.identity,
                controlled=variable in declared.values(),
                reason=(
                    f"only one run declares a derived input for {product!r} on {variable!r}"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        same_value = canonical_json(item_left.value) == canonical_json(item_right.value)
        if item_left.identity == item_right.identity and same_value:
            continue
        if item_left.value is None or item_right.value is None:
            differences.append(FieldDifference(
                field_path=f"derived_input[{product}].{variable}",
                baseline=item_left.value,
                actual=item_right.value,
                controlled=True,
                reason=(
                    "the run's actual value for this controlled variable is not evidenced "
                    "(no Variant parameter / FeatureRequest identity was read back)"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        if same_value:
            # Identical controlled values cannot explain differing derived identities.
            differences.append(FieldDifference(
                field_path=f"derived_input[{product}].{variable}",
                baseline=item_left.value,
                actual=item_right.value,
                controlled=True,
                reason=(
                    f"both runs report {variable}={canonical_json(item_left.value)} but their "
                    "derived input identities differ; a declared variable that did not change "
                    "explains nothing"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        if not item_left.variable == item_right.variable:
            differences.append(FieldDifference(
                field_path=f"derived_input[{product}].variable",
                baseline=item_left.variable,
                actual=item_right.variable,
                controlled=False,
                reason="the two runs attribute the same derived product to different variables",
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        # ``variable`` is the controlled variable NAME a derived input varies on;
        # ``declared`` maps field_path -> name, so look the name up in its values.
        name = variable if variable in set(declared.values()) else None
        if name is None:
            differences.append(FieldDifference(
                field_path=f"derived_input[{product}].{variable}",
                baseline=item_left.value,
                actual=item_right.value,
                controlled=False,
                reason=(
                    f"derived input {product!r} differs on {variable!r}, which is not a "
                    "declared controlled variable"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        if item_left.identity == item_right.identity:
            differences.append(FieldDifference(
                field_path=f"derived_input[{product}].{variable}",
                baseline=item_left.value,
                actual=item_right.value,
                controlled=True,
                reason=(
                    f"declared controlled variable {name!r} differs but the derived "
                    "identity is identical; the declaration does not explain a change"
                ),
                allowed=False,
                identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
            ))
            continue
        declaration = plan.controlled_variable(name)
        permitted = declaration is not None and all(
            declaration.permits(side) for side in (item_left.value, item_right.value)
        )
        differences.append(FieldDifference(
            field_path=f"derived_input[{product}].{variable}",
            baseline=item_left.value,
            actual=item_right.value,
            controlled=True,
            reason=(
                f"derived identity differs as explained by controlled variable {name!r}"
                if permitted else
                f"controlled variable {name!r} took a value outside its declared domain"
            ),
            allowed=permitted,
            identity_class=InputIdentityClass.CONTROLLED_DERIVED.value,
        ))
    return differences





def partition_comparison_group(
    evidences: Sequence[RunEvidence],
    *,
    path: str,
    baseline_run_id: str | None = None,
) -> ComparisonGroup:
    """Form one path's comparison group; everything else is excluded with a reason.

    The two evaluation paths are partitioned separately, so a HFQ forward-return
    ranking and a raw-execution ranking can never be merged into one score.
    """
    if path not in EVALUATION_PATHS:
        raise ValueError(f"path must be one of {EVALUATION_PATHS}, got {path!r}")
    usable = [item for item in evidences if path in item.available_paths]
    if not usable:
        return ComparisonGroup(path=path, comparable=(), excluded=tuple(
            (item.strategy_run_id, ComparisonVerdict(
                ComparisonStatus.BLOCKED, path,
                blocked_reasons=_blocked_reasons(item, path),
                candidate_run_id=item.strategy_run_id))
            for item in evidences
        ))
    anchor_id = baseline_run_id or usable[0].strategy_run_id
    anchor = next((item for item in usable if item.strategy_run_id == anchor_id), None)
    if anchor is None:
        raise ValueError(f"baseline_run_id {anchor_id!r} is not among the supplied runs")
    comparable: list[str] = [anchor.strategy_run_id]
    excluded: list[tuple[str, ComparisonVerdict]] = []
    for item in evidences:
        if item.strategy_run_id == anchor.strategy_run_id:
            continue
        verdict = compare_runs(anchor, item, path=path)
        if verdict.allowed_into_comparison:
            if path in item.available_paths:
                comparable.append(item.strategy_run_id)
            else:
                excluded.append((item.strategy_run_id, verdict))
        else:
            excluded.append((item.strategy_run_id, verdict))
    return ComparisonGroup(path=path, comparable=tuple(comparable), excluded=tuple(excluded))


def comparison_groups(
    evidences: Iterable[RunEvidence],
) -> tuple[ComparisonGroup, ...]:
    """Both comparison groups for one experiment population, kept apart."""
    materialized = tuple(evidences)
    return (
        partition_comparison_group(materialized, path=SIGNAL_EVALUATION),
        partition_comparison_group(materialized, path=PORTFOLIO_BACKTEST),
    )
