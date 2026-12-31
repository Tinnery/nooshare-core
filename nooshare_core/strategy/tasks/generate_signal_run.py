"""GenerateSignalRun — Strategy's signal-production use case.

One run, one immutable Signal Dataset:

    resolve thesis + params -> Preflight -> freeze the run manifest
      -> Backtest Historical Runtime session (market) + Feature Reader (features)
      -> drive Thesis.generate_signals() per decision day
      -> validate the batch -> publish in one transaction

The Task orchestrates; it does not implement. Market history, the trading
calendar and as-of truncation come from Backtest's public Runtime API (never a
second clock, never a Marketdata connection); published feature values come from
``infrastructure.feature_reader``; validation lives in
``infrastructure.signal_dataset_writer`` and SQL in
``infrastructure.lab_persistence``. Nothing here computes an indicator, orders
events, decides available-time, generates an order, simulates a fill, or touches
an account.

Warmup: ``warmup_days`` drives the thesis over earlier decision days so state and
rolling windows are warm, while only signals dated inside ``[start, end]`` are
published. The warmup input is fingerprinted too — used input that is not
recorded cannot later be claimed as evidence.

Universe input: exactly one of a published ``UniverseDataset`` (per-day
membership) or the legacy static ``Universe`` list (same set every day). The Task
resolves either into one Strategy-owned ``RunUniverse`` view; Backtest's runtime
``Universe`` is built only from the view's union so history can be loaded. The
union is never handed to a Thesis as the day's candidates: every decision day,
including warmup days, gets ``members_on(decision_day)``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import nooshare_core.backtest
from nooshare_core.backtest.historical_runtime.api import (
    SOURCE_HFQ,
    CalendarCoverageError,
    open_market_session,
    open_multi_market_session,
)
from nooshare_core.backtest.historical_runtime.models import Signal
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.contract.artifact import PluginArtifact, resolve_run_identity
from nooshare_core.strategy.experiments.comparison import (
    ComparisonStatus,
    RunEvidence,
    classify_input_identities,
    validate_run_against_plan,
)
from nooshare_core.strategy.experiments.persistence import (
    ExperimentDefinitionIntegrityError,
    ExperimentNotFoundError,
    get_experiment,
    get_experiment_variant,
)
from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_INCOMPLETE_LEGACY_SCOPE,
    IDENTITY_INCOMPLETE_NO_EXPERIMENT,
    ResearchPlan,
    ResearchPlanError,
    resolve_plan,
)
from nooshare_core.strategy.experiments.research_policy import (
    ST_FACT_COVERAGE_CEILING,
    ST_FACT_COVERAGE_FLOOR,
    parse_st_policy,
)
from nooshare_core.strategy.infrastructure.feature_reader import (
    CHANGE_POINT_PRODUCT,
    FeatureReader,
    FeatureRequestSet,
    FeatureSeries,
    FeatureSeriesSet,
)
from nooshare_core.strategy.infrastructure.lab_persistence import persist_strategy_run
from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    StrategyRunRecord,
    build_dataset_ref,
    validate_identity,
    validate_signals,
)
from nooshare_core.strategy.infrastructure.signal_history import (
    HistorySignalError,
    load_history_signal_dataset,
)
from nooshare_core.strategy.infrastructure.st_fact_reader import (
    STFactCoverageError,
    STFactReader,
)
from nooshare_core.strategy.infrastructure.universe_dataset_reader import (
    UniverseDatasetIntegrityError,
    UniverseDatasetNotFoundError,
    UniverseDatasetReader,
)
from nooshare_core.strategy.theses.catalog import ThesisSpec, resolve
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.thesis import (
    DecisionBatch,
    params_from_mapping,
    params_sha256,
)
from nooshare_core.strategy.universes.run_universe import (
    DatasetRunUniverse,
    RunUniverse,
    StaticRunUniverse,
)

EXIT_POLICIES = ("signal-exits", "hold-to-end")
"""Exit policies Strategy can declare. Backtest owns their execution semantics
(``nooshare_core.backtest.tasks.run_portfolio_backtest.EXIT_POLICIES``); this tuple
exists so an undeclarable policy is refused here instead of at consume time."""


def _emit_signal_run_phase(phase: str, **metrics: Any) -> None:
    """Emit bounded, non-sensitive progress evidence for long historical runs."""
    payload = {"phase": phase, **metrics}
    print(
        "PRO_SIGNAL_RUN_PHASE="
        + json.dumps(payload, sort_keys=True, separators=(",", ":")),
        flush=True,
    )




class SignalRunPreflightError(ValueError):
    """The run was refused before anything was persisted."""


@dataclass(frozen=True)
class SignalRunRequest:
    """Everything the CLI hands the Task — parsed, not interpreted.

    ``universe`` (legacy static list) and ``universe_dataset_id`` are mutually
    exclusive; ``plan_signal_run`` refuses both or neither. The static field is
    kept until the legacy path is formally retired.
    """

    thesis_id: str | None
    start_date: date
    end_date: date
    db_url: str
    variant_id: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    universe: Universe | None = None
    universe_dataset_id: str | None = None
    historical_signal_run_id: str | None = None
    strategy_run_id: str | None = None
    warmup_days: int = 0
    exit_policy: str | None = None
    st_policy: str | None = None
    source_product: str = SOURCE_HFQ
    feature_producer_run_id: str | None = None
    feature_version: str | None = None
    feature_source_fingerprint: str | None = None
    artifact: PluginArtifact | None = None
    strategy_repo_commit_hash: str | None = None
    plugin_artifact_sha256: str | None = None
    contract_version: str | None = None


@dataclass(frozen=True)
class SignalRunPlan:
    """The frozen run manifest — what a dry run reports and a real run records."""

    strategy_run_id: str
    thesis: dict[str, Any]
    params: dict[str, Any]
    params_sha256: str
    param_schema_version: str
    universe_listing_ids: tuple[str, ...]
    universe_content_hash: str
    universe_tag: str
    universe_source: str
    universe_dataset_id: str | None
    universe_manifest: dict[str, Any]
    universe_coverage: dict[str, Any]
    historical_signal_run_id: str | None
    historical_signal_content_hash: str | None
    historical_decision_day: date | None
    start_date: date
    end_date: date
    warmup_days: int
    exit_policy: str | None
    source_product: str
    feature_request: dict[str, Any] | None
    research_policy: dict[str, Any]
    contract_version: str
    experiment_id: str | None = None
    variant_id: str | None = None
    research_plan: dict[str, Any] | None = None
    research_plan_sha256: str | None = None
    identity_completeness: str = IDENTITY_INCOMPLETE_NO_EXPERIMENT

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dry-run report: the manifest, nothing persisted."""
        return {
            "dry_run": True,
            "persisted": False,
            "strategy_run_id": self.strategy_run_id,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "research_plan": self.research_plan,
            "research_plan_sha256": self.research_plan_sha256,
            "identity_completeness": self.identity_completeness,
            "thesis": self.thesis,
            "params": self.params,
            "params_sha256": self.params_sha256,
            "param_schema_version": self.param_schema_version,
            "universe": self.universe_manifest,
            "universe_source": self.universe_source,
            "universe_dataset_id": self.universe_dataset_id,
            "universe_coverage": self.universe_coverage,
            "historical_signal_run_id": self.historical_signal_run_id,
            "historical_signal_content_hash": self.historical_signal_content_hash,
            "historical_decision_day": (
                None
                if self.historical_decision_day is None
                else self.historical_decision_day.isoformat()
            ),
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "warmup_days": self.warmup_days,
            "exit_policy": self.exit_policy,
            "source_product": self.source_product,
            "feature_request": self.feature_request,
            "research_policy": self.research_policy,
            "contract_version": self.contract_version,
            "backtest_runtime_version": nooshare_core.backtest.__version__,
        }


@dataclass(frozen=True)
class SignalRunResult:
    """What a published run reports back to the caller."""

    plan: SignalRunPlan
    content_hash: str
    schema_version: str
    row_count: int
    ordering: str
    signal_count: int
    entry_count: int
    exit_count: int
    selection_row_count: int
    decision_day_count: int
    listing_ids: tuple[str, ...]
    first_signal_date: date | None
    last_signal_date: date | None
    input_fingerprints: tuple[dict[str, Any], ...]
    identity_verification: str
    strategy_repo_commit_hash: str
    plugin_artifact_sha256: str
    thesis_state: dict[str, Any]
    universe_coverage: dict[str, Any]

    @property
    def strategy_run_id(self) -> str:
        return self.plan.strategy_run_id

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable report — the CLI prints exactly this."""
        return {
            "strategy_run_id": self.plan.strategy_run_id,
            "experiment_id": self.plan.experiment_id,
            "variant_id": self.plan.variant_id,
            "research_plan_sha256": self.plan.research_plan_sha256,
            "identity_completeness": self.plan.identity_completeness,
            "plugin_id": self.plan.thesis["plugin_id"],
            "plugin_version": self.plan.thesis["plugin_version"],
            "params": self.plan.params,
            "params_sha256": self.plan.params_sha256,
            "param_schema_version": self.plan.param_schema_version,
            "universe": self.plan.universe_manifest,
            "universe_source": self.plan.universe_source,
            "universe_dataset_id": self.plan.universe_dataset_id,
            "universe_coverage": self.universe_coverage,
            "start_date": self.plan.start_date.isoformat(),
            "end_date": self.plan.end_date.isoformat(),
            "warmup_days": self.plan.warmup_days,
            "exit_policy": self.plan.exit_policy,
            "source_product": self.plan.source_product,
            "feature_request": self.plan.feature_request,
            "research_policy": self.plan.research_policy,
            "input_fingerprints": list(self.input_fingerprints),
            "strategy_repo_commit_hash": self.strategy_repo_commit_hash,
            "plugin_artifact_sha256": self.plugin_artifact_sha256,
            "contract_version": self.plan.contract_version,
            "identity_verification": self.identity_verification,
            "signal_dataset_schema_version": self.schema_version,
            "signal_dataset_content_hash": self.content_hash,
            "signal_dataset_row_count": self.row_count,
            "signal_dataset_ordering": self.ordering,
            "signal_count": self.signal_count,
            "entry_count": self.entry_count,
            "exit_count": self.exit_count,
            "selection_row_count": self.selection_row_count,
            "decision_day_count": self.decision_day_count,
            "first_signal_date": (
                None if self.first_signal_date is None else self.first_signal_date.isoformat()
            ),
            "last_signal_date": (
                None if self.last_signal_date is None else self.last_signal_date.isoformat()
            ),
            "thesis_state": self.thesis_state,
            "backtest_runtime_version": nooshare_core.backtest.__version__,
        }


def _resolve_run_universe(request: SignalRunRequest) -> RunUniverse:
    """Resolve exactly one Universe input into the Strategy-owned view.

    Both/neither is refused before a session is opened. A dataset identity is
    verified by the Reader (definition, hash, counts) at this point, so an
    unreadable artifact fails Preflight instead of surfacing mid-run.
    """
    has_static = request.universe is not None
    has_dataset = request.universe_dataset_id is not None
    if has_static == has_dataset:
        raise SignalRunPreflightError(
            "exactly one Universe input is required: pass either universe=... "
            "(legacy static list) or universe_dataset_id=..., not both and not neither"
        )
    if has_dataset:
        reader = UniverseDatasetReader(request.db_url)
        try:
            dataset = reader.get(request.universe_dataset_id)
        except (UniverseDatasetNotFoundError, UniverseDatasetIntegrityError) as exc:
            raise SignalRunPreflightError(
                f"universe dataset {request.universe_dataset_id} cannot be used: {exc}"
            ) from exc
        return DatasetRunUniverse(dataset)
    return StaticRunUniverse(request.universe)


def _coverage_report(
    view: RunUniverse, request: SignalRunRequest, *, warmup_checked: bool
) -> dict[str, Any]:
    """Say exactly what the run knows about coverage — never more.

    A dry run has verified the requested output window only; the driven window
    starts at ``session.warmup_start_date``, which cannot be known without
    opening a market session. The report says so instead of implying a check
    that did not happen.
    """
    coverage = view.coverage
    report: dict[str, Any] = {
        "coverage_source": view.manifest().get("source"),
        "coverage_start_date": None if coverage is None else coverage[0].isoformat(),
        "coverage_end_date": None if coverage is None else coverage[1].isoformat(),
        "requested_start_date": request.start_date.isoformat(),
        "requested_end_date": request.end_date.isoformat(),
        "output_window_covered": True,
        "warmup_coverage_checked": warmup_checked,
    }
    if not warmup_checked:
        report["warmup_coverage_note"] = (
            "a dry run does not open a market session, so warmup coverage is "
            "checked against [session.warmup_start_date, end_date] before "
            "features are read and before the thesis is driven"
        )
    return report


def _load_history(request: SignalRunRequest, spec: ThesisSpec, params: Any):
    """Load the named historical Signal Dataset for cooldown continuation."""
    if request.historical_signal_run_id is None:
        return None
    try:
        history = load_history_signal_dataset(
            request.db_url, request.historical_signal_run_id
        )
    except HistorySignalError as exc:
        raise SignalRunPreflightError(str(exc)) from exc
    if history.plugin_id != spec.plugin_id:
        raise SignalRunPreflightError(
            f"history {history.strategy_run_id!r} belongs to thesis "
            f"{history.plugin_id!r}, not {spec.plugin_id!r}"
        )
    if history.params != params.canonical():
        raise SignalRunPreflightError(
            f"history {history.strategy_run_id!r} uses different parameters; "
            "a changed parameter set is a new strategy instance and must not "
            "inherit cooldown state"
        )
    if history.last_decision_day >= request.start_date:
        raise SignalRunPreflightError(
            f"history {history.strategy_run_id!r} ends on "
            f"{history.last_decision_day}, on or after the new run start "
            f"{request.start_date}; history must precede the new window"
        )
    return history


def _resolve_research_plan(
    request: SignalRunRequest,
    variant: Any,
    universe_manifest: dict[str, Any],
    view: RunUniverse,
    spec: ThesisSpec,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """Resolve the versioned ResearchPlan governing this run, fail-closed.

    A Variant-bound run inherits its Experiment's plan; the resolved canonical
    content is frozen into the run so history never depends on the mutable
    Experiment row. An ad-hoc run has no plan and is recorded as identity
    incomplete instead of being given a fabricated one. A run whose facts
    contradict the plan is refused here, before any market session is opened.
    """
    if variant is None:
        return None, None, IDENTITY_INCOMPLETE_NO_EXPERIMENT
    try:
        experiment = get_experiment(request.db_url, variant.experiment_id)
    except (ExperimentNotFoundError, ValueError) as exc:
        raise SignalRunPreflightError(
            f"experiment {variant.experiment_id!r} for variant {variant.variant_id!r} "
            f"cannot be read: {exc}"
        ) from exc
    try:
        plan, completeness = resolve_plan(
            experiment_scope=experiment.research_scope,
            run_overrides=None,
        )
    except ResearchPlanError as exc:
        raise SignalRunPreflightError(f"ResearchPlan contract violation: {exc}") from exc
    if plan is None:
        return None, None, IDENTITY_INCOMPLETE_LEGACY_SCOPE

    evidence = RunEvidence(
        strategy_run_id=request.strategy_run_id or "pending",
        experiment_id=variant.experiment_id,
        variant_id=variant.variant_id,
        plan=plan,
        plan_sha256=plan.sha256(),
        identity_completeness=completeness,
        plugin_id=spec.plugin_id,
        plugin_version=spec.plugin_version,
        code_sha=None,
        universe_dataset_id=universe_manifest.get("universe_dataset_id"),
        universe_content_hash=view.content_hash(),
        common_inputs={},
        derived_inputs=(),
        output_identity=None,
        available_paths=(),
    )
    verdict = validate_run_against_plan(plan, evidence, require_input_identities=False)
    if verdict.status in (ComparisonStatus.NOT_COMPARABLE, ComparisonStatus.BLOCKED):
        # A forbidden difference refuses the run. Insufficient identity does not:
        # Design records it and excludes the run from formal comparison instead.
        raise SignalRunPreflightError(
            "run does not satisfy its ResearchPlan contract: "
            + json.dumps(verdict.report(), ensure_ascii=False, sort_keys=True)
        )
    return json.loads(plan.canonical_json()), plan.sha256(), completeness


def _validate_inputs_against_plan(
    plan: SignalRunPlan,
    fingerprints: list[dict[str, Any]],
    identity: Mapping[str, Any],
) -> None:
    """Pre-publication contract check against the inputs actually consumed.

    The declared conditions were checked before the session opened; this check
    uses the real input identities and the resolved code identity, and refuses
    publication on a forbidden difference. Insufficient identity is recorded
    (``identity_completeness``) rather than refused, per Design R2.4.
    """
    if plan.research_plan is None:
        return
    try:
        resolved = ResearchPlan.from_mapping(plan.research_plan)
    except ResearchPlanError as exc:
        raise SignalRunPreflightError(
            f"resolved ResearchPlan does not re-parse before publication: {exc}"
        ) from exc
    common_inputs, derived_inputs = classify_input_identities(
        resolved, fingerprints, actual_values=plan.params
    )
    evidence = RunEvidence(
        strategy_run_id=plan.strategy_run_id,
        experiment_id=plan.experiment_id,
        variant_id=plan.variant_id,
        plan=resolved,
        plan_sha256=plan.research_plan_sha256,
        identity_completeness=plan.identity_completeness,
        plugin_id=plan.thesis["plugin_id"],
        plugin_version=plan.thesis["plugin_version"],
        code_sha=identity["strategy_repo_commit_hash"],
        universe_dataset_id=plan.universe_dataset_id,
        universe_content_hash=plan.universe_content_hash,
        common_inputs=common_inputs,
        derived_inputs=derived_inputs,
        output_identity=None,
        available_paths=(),
    )
    verdict = validate_run_against_plan(resolved, evidence)
    if verdict.status in (ComparisonStatus.NOT_COMPARABLE, ComparisonStatus.BLOCKED):
        raise SignalRunPreflightError(
            "consumed inputs do not satisfy the ResearchPlan contract: "
            + json.dumps(verdict.report(), ensure_ascii=False, sort_keys=True)
        )


def _bind_cpo_feature_identity(
    request_set: FeatureRequestSet,
    request: SignalRunRequest,
) -> FeatureRequestSet:
    cpo_requests = [
        item for item in request_set.requests if item.product == CHANGE_POINT_PRODUCT
    ]
    supplied = (
        request.feature_producer_run_id,
        request.feature_version,
        request.feature_source_fingerprint,
    )
    if cpo_requests:
        if not all(value is not None for value in supplied):
            raise SignalRunPreflightError(
                "CPO feature input requires feature_producer_run_id, feature_version "
                "and feature_source_fingerprint; bind one exact completed Producer Run"
            )
        try:
            return request_set.bind_product_identity(
                CHANGE_POINT_PRODUCT,
                producer_run_id=request.feature_producer_run_id,
                feature_version=request.feature_version,
                source_fingerprint=request.feature_source_fingerprint,
            )
        except ValueError as exc:
            raise SignalRunPreflightError(str(exc)) from exc
    if any(value is not None for value in supplied):
        raise SignalRunPreflightError(
            "CPO feature source identity was supplied for a run that does not request the CPO product"
        )
    return request_set


def _prepare_run(
    request: SignalRunRequest,
) -> tuple[ThesisSpec, Any, RunUniverse, SignalRunPlan, Any]:
    """Resolve and freeze everything the manifest needs, without a session."""
    try:
        st_policy = parse_st_policy(request.st_policy)
    except ValueError as exc:
        raise SignalRunPreflightError(str(exc)) from exc

    variant = None
    if request.variant_id is not None:
        if request.params:
            raise SignalRunPreflightError(
                "--param overrides are not allowed with --variant-id; "
                "the Variant owns the complete normalized parameter snapshot"
            )
        try:
            variant = get_experiment_variant(request.db_url, request.variant_id)
        except (ExperimentNotFoundError, ExperimentDefinitionIntegrityError, ValueError) as exc:
            raise SignalRunPreflightError(
                f"variant {request.variant_id!r} cannot be used: {exc}"
            ) from exc
        if request.thesis_id is not None and request.thesis_id != variant.plugin_id:
            raise SignalRunPreflightError(
                f"thesis {request.thesis_id!r} does not match Variant Plugin "
                f"{variant.plugin_id!r}"
            )
        try:
            spec = resolve(variant.plugin_id)
        except ValueError as exc:
            raise SignalRunPreflightError(
                f"Variant Plugin {variant.plugin_id!r} is not available in this checkout"
            ) from exc
        if spec.plugin_version != variant.plugin_version:
            raise SignalRunPreflightError(
                "Variant Plugin version no longer matches the current Thesis Catalog"
            )
        params = params_from_mapping(spec.params_type, variant.params)
        canonical_params = params.canonical()
        if canonical_params != variant.params:
            raise SignalRunPreflightError(
                "Variant parameters are not in canonical normalized form"
            )
        if params_sha256(canonical_params) != variant.params_sha256:
            raise SignalRunPreflightError(
                "Variant params_sha256 does not match its canonical parameters"
            )
    else:
        if request.thesis_id is None:
            raise SignalRunPreflightError(
                "an ad-hoc run requires thesis_id; use variant_id for a Variant-bound run"
            )
        spec = resolve(request.thesis_id)
        params = params_from_mapping(spec.params_type, dict(request.params))

    if variant is not None and request.universe_dataset_id is None:
        raise SignalRunPreflightError(
            "variant-bound runs require a published UniverseDataset: pass "
            "universe_dataset_id=... instead of the legacy static universe"
        )

    if request.start_date > request.end_date:
        raise SignalRunPreflightError(
            f"start_date {request.start_date} is after end_date {request.end_date}"
        )
    if request.warmup_days < 0:
        raise SignalRunPreflightError("warmup_days must be >= 0")
    if st_policy.excludes_st and request.start_date < ST_FACT_COVERAGE_FLOOR:
        raise SignalRunPreflightError(
            "ST research policy coverage starts "
            f"{ST_FACT_COVERAGE_FLOOR.isoformat()}; requested start "
            f"{request.start_date.isoformat()} is NOT COVERED (not NORMAL)"
        )
    if st_policy.excludes_st and request.end_date > ST_FACT_COVERAGE_CEILING:
        raise SignalRunPreflightError(
            "ST research policy coverage ends "
            f"{ST_FACT_COVERAGE_CEILING.isoformat()} (observation horizon); "
            f"requested end {request.end_date.isoformat()} is NOT COVERED (not NORMAL)"
        )

    view = _resolve_run_universe(request)
    if not view.all_listing_ids:
        raise SignalRunPreflightError(
            "universe must contain at least one listing_id"
        )
    if not view.coverage_contains(request.start_date, request.end_date):
        coverage = view.coverage
        raise SignalRunPreflightError(
            f"universe coverage "
            f"[{coverage[0]}, {coverage[1]}] does not contain the requested "
            f"window [{request.start_date}, {request.end_date}]"
        )

    history = _load_history(request, spec, params)
    exit_policy = _resolve_exit_policy(spec, request.exit_policy)

    runtime_universe = Universe.of(view.all_listing_ids)
    request_set_factory = getattr(params, "feature_request_set", None)
    if callable(request_set_factory):
        feature_request_set = request_set_factory(
            runtime_universe, request.start_date, request.end_date
        )
        if feature_request_set is not None and not isinstance(
            feature_request_set, FeatureRequestSet
        ):
            raise SignalRunPreflightError(
                f"thesis {spec.plugin_id!r} feature_request_set returned "
                f"{type(feature_request_set).__name__}, expected FeatureRequestSet"
            )
        if feature_request_set is not None:
            feature_request_set = _bind_cpo_feature_identity(feature_request_set, request)
        feature_request = (
            None if feature_request_set is None else feature_request_set.canonical()
        )
        has_feature_input = feature_request_set is not None
    else:
        single_request = params.feature_request(
            runtime_universe, request.start_date, request.end_date
        )
        if single_request is not None:
            single_set = _bind_cpo_feature_identity(
                FeatureRequestSet((single_request,)), request
            )
            single_request = single_set.requests[0]
        feature_request = (
            None if single_request is None else single_request.canonical()
        )
        has_feature_input = single_request is not None

    if spec.input_mode == "feature" and not has_feature_input:
        raise SignalRunPreflightError(
            f"thesis {spec.plugin_id!r} is declared as feature-input but its "
            "params declare no feature request"
        )
    if spec.input_mode == "market" and has_feature_input:
        raise SignalRunPreflightError(
            f"thesis {spec.plugin_id!r} is declared as market-input but its "
            "params declare feature input"
        )

    universe_manifest = view.manifest()
    research_plan, plan_sha256, identity_completeness = _resolve_research_plan(
        request, variant, universe_manifest, view, spec
    )
    plan = SignalRunPlan(
        strategy_run_id=request.strategy_run_id or f"srun-{uuid.uuid4().hex[:12]}",
        thesis=spec.describe(),
        params=params.canonical(),
        params_sha256=params_sha256(params.canonical()),
        param_schema_version=params.schema_version,
        universe_listing_ids=view.all_listing_ids,
        universe_content_hash=view.content_hash(),
        universe_tag=universe_manifest["tag"],
        universe_source=universe_manifest["source"],
        universe_dataset_id=universe_manifest.get("universe_dataset_id"),
        universe_manifest=universe_manifest,
        universe_coverage=_coverage_report(view, request, warmup_checked=False),
        historical_signal_run_id=(
            None if history is None else history.strategy_run_id
        ),
        historical_signal_content_hash=(
            None if history is None else history.content_hash
        ),
        historical_decision_day=(
            None if history is None else history.last_decision_day
        ),
        start_date=request.start_date,
        end_date=request.end_date,
        warmup_days=request.warmup_days,
        exit_policy=exit_policy,
        source_product=request.source_product,
        feature_request=feature_request,
        research_policy=st_policy.to_manifest(),
        contract_version=PLUGIN_CONTRACT_VERSION,
        experiment_id=None if variant is None else variant.experiment_id,
        variant_id=None if variant is None else variant.variant_id,
        research_plan=research_plan,
        research_plan_sha256=plan_sha256,
        identity_completeness=identity_completeness,
    )
    return spec, params, view, plan, history


def plan_signal_run(request: SignalRunRequest) -> SignalRunPlan:
    """Preflight and freeze the run manifest. Reads nothing that can fail late.

    This is the whole ``--dry-run`` path: it resolves the thesis, validates the
    parameters, resolves the Universe input read-only, refuses an ENTRY-only run
    without an explicit exit policy, and freezes identity — without opening a
    market session, reading features, building an artifact, or writing a row.
    """
    return _prepare_run(request)[3]


def _resolve_exit_policy(spec: ThesisSpec, requested: str | None) -> str | None:
    """Refuse an ENTRY-only run that does not say how positions close."""
    if requested is not None and requested not in EXIT_POLICIES:
        raise SignalRunPreflightError(
            f"unknown exit policy {requested!r}; expected one of "
            f"{', '.join(EXIT_POLICIES)}"
        )
    if not spec.produces_exits and requested is None:
        raise SignalRunPreflightError(
            f"thesis {spec.plugin_id!r} emits ENTRY only: the dataset cannot close "
            "a position, so the run must declare --exit-policy "
            f"({'|'.join(EXIT_POLICIES)}) explicitly"
        )
    return requested


def generate_signal_run(request: SignalRunRequest) -> SignalRunResult:
    """Run one StrategyRun end to end and publish its immutable Signal Dataset."""
    phase_started = time.perf_counter()
    _emit_signal_run_phase("prepare_begin")
    spec, params, view, plan, history = _prepare_run(request)
    _emit_signal_run_phase(
        "prepare_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        listing_count=len(view.all_listing_ids),
        warmup_days=plan.warmup_days,
    )

    identity, verification = resolve_run_identity(
        request.artifact,
        strategy_repo_commit_hash=request.strategy_repo_commit_hash,
        plugin_artifact_sha256=request.plugin_artifact_sha256,
        contract_version=request.contract_version,
    )
    if identity["contract_version"] != PLUGIN_CONTRACT_VERSION:
        raise SignalRunPreflightError(
            f"artifact was built against Plugin Contract "
            f"{identity['contract_version']!r}, this runtime speaks "
            f"{PLUGIN_CONTRACT_VERSION!r}"
        )

    runtime_universe = Universe.of(view.all_listing_ids)

    # The thesis (and its restored state) is created before the session so a
    # stateful plugin can declare how far back the Host's official trading
    # calendar must reach (e.g. the oldest restored last ENTRY for cooldown).
    thesis = spec.create(plan.strategy_run_id, params)
    calendar_start: date | None = None
    if history is not None:
        restore = getattr(thesis, "restore_state", None)
        if not callable(restore):
            raise SignalRunPreflightError(
                f"thesis {spec.plugin_id!r} does not support historical cooldown state"
            )
        restore(history.cooldown_state())
        requirement = getattr(thesis, "calendar_coverage_start", None)
        if not callable(requirement):
            raise SignalRunPreflightError(
                f"thesis {spec.plugin_id!r} restores historical state but cannot "
                "declare the trading-calendar coverage it needs "
                "(calendar_coverage_start); refusing to count trading days on a "
                "resumed calendar that starts after the restored history"
            )
        calendar_start = requirement()
        if calendar_start is not None and not isinstance(calendar_start, date):
            raise SignalRunPreflightError(
                "calendar_coverage_start must return a date or None"
            )

    phase_started = time.perf_counter()
    _emit_signal_run_phase(
        "market_session_open_begin",
        listing_count=len(runtime_universe),
    )
    try:
        session = _open_session(request, runtime_universe, calendar_start=calendar_start)
    except CalendarCoverageError as exc:
        _emit_signal_run_phase(
            "market_session_open_failed",
            exception_type=type(exc).__name__,
        )
        raise SignalRunPreflightError(
            "trading calendar coverage required by the restored state cannot be "
            f"provided: {exc}"
        ) from exc
    _check_warmup(session, plan.warmup_days)
    driven_start = session.warmup_start_date
    _emit_signal_run_phase(
        "market_session_open_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        calendar_day_count=len(session.clock.calendar.trading_days),
        driven_start=driven_start.isoformat(),
        driven_end=plan.end_date.isoformat(),
    )

    # The Dataset must cover the whole driven window, not just the output window:
    # the thesis advances state on warmup days and asks for that day's members.
    # Refuse before reading features or creating the thesis, so a short dataset
    # cannot produce a half-warm run.
    if not view.coverage_contains(driven_start, plan.end_date):
        coverage = view.coverage
        raise SignalRunPreflightError(
            f"universe coverage "
            f"[{coverage[0]}, {coverage[1]}] does not contain the driven window "
            f"[{driven_start}, {plan.end_date}] "
            f"(warmup_days={plan.warmup_days}); shorten the run or extend the dataset"
        )
    universe_coverage = _coverage_report(view, request, warmup_checked=True)
    universe_coverage["driven_start_date"] = driven_start.isoformat()
    universe_coverage["driven_end_date"] = plan.end_date.isoformat()

    st_policy = parse_st_policy(request.st_policy)
    st_facts = None
    if st_policy.excludes_st:
        phase_started = time.perf_counter()
        _emit_signal_run_phase("st_fact_read_begin", listing_count=len(view.all_listing_ids))
        try:
            st_facts = STFactReader(request.db_url).read(
                st_policy,
                view.all_listing_ids,
                driven_start,
                plan.end_date,
            )
        except STFactCoverageError as exc:
            _emit_signal_run_phase(
                "st_fact_read_failed",
                exception_type=type(exc).__name__,
            )
            raise SignalRunPreflightError(str(exc)) from exc
        _emit_signal_run_phase(
            "st_fact_read_complete",
            elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        )

    # Features are read over the DRIVEN window (warmup included), for the full
    # Dataset union: FeatureSeries is input data, not the day's membership. The
    # plan records the declared request; the fingerprint below records what was
    # actually consumed.
    phase_started = time.perf_counter()
    _emit_signal_run_phase(
        "feature_read_begin",
        listing_count=len(runtime_universe),
        start_date=driven_start.isoformat(),
        end_date=plan.end_date.isoformat(),
    )
    series = _read_features(
        request.db_url,
        params,
        runtime_universe,
        driven_start=driven_start,
        end_date=plan.end_date,
        request=request,
    )
    if isinstance(series, FeatureSeriesSet):
        feature_row_count = sum(item.source_row_count for item in series.series)
        feature_series_count = len(series.series)
    elif series is None:
        feature_row_count = 0
        feature_series_count = 0
    else:
        feature_row_count = series.source_row_count
        feature_series_count = 1
    _emit_signal_run_phase(
        "feature_read_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        feature_row_count=feature_row_count,
        feature_series_count=feature_series_count,
    )

    phase_started = time.perf_counter()
    _emit_signal_run_phase("market_fingerprint_begin")
    market_fingerprint = session.input_fingerprint()
    _emit_signal_run_phase(
        "market_fingerprint_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        row_count=market_fingerprint.row_count,
    )
    fingerprints: list[dict[str, Any]] = [
        {"kind": "market", **market_fingerprint.to_dict()}
    ]
    if calendar_start is not None:
        # The calendar boundary is part of the input evidence. A calendar
        # extended for restored state is recorded separately from the market
        # input and never as a market-data warmup extension.
        fingerprints.append({"kind": "calendar", **session.calendar_evidence()})
    if series is not None:
        phase_started = time.perf_counter()
        _emit_signal_run_phase("feature_fingerprint_begin")
        if isinstance(series, FeatureSeriesSet):
            fingerprints.extend(item.to_dict() for item in series.fingerprints())
        else:
            fingerprints.append(series.fingerprint().to_dict())
        _emit_signal_run_phase(
            "feature_fingerprint_complete",
            elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
            feature_fingerprint_count=(
                len(series.series) if isinstance(series, FeatureSeriesSet) else 1
            ),
        )
    if st_facts is not None:
        fingerprints.append(st_facts.fingerprint())

    phase_started = time.perf_counter()
    _emit_signal_run_phase("input_plan_validation_begin")
    _validate_inputs_against_plan(plan, fingerprints, identity)
    _emit_signal_run_phase(
        "input_plan_validation_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        fingerprint_count=len(fingerprints),
    )
    bind_run_context = getattr(thesis, "bind_run_context", None)
    if callable(bind_run_context):
        bind_run_context(
            experiment_id=plan.experiment_id,
            variant_id=plan.variant_id,
            universe_manifest=plan.universe_manifest,
            universe_dataset_id=plan.universe_dataset_id,
            universe_membership_hash=plan.universe_content_hash,
            universe_listing_ids=plan.universe_listing_ids,
            cohort_start_date=plan.start_date,
            cohort_end_date=plan.end_date,
            driven_start_date=driven_start,
            driven_end_date=plan.end_date,
            warmup_days=plan.warmup_days,
            input_fingerprints=tuple(fingerprints),
            research_plan_sha256=plan.research_plan_sha256,
            identity_completeness=plan.identity_completeness,
            source_product=plan.source_product,
            exit_policy=plan.exit_policy,
            strategy_repo_commit_hash=identity["strategy_repo_commit_hash"],
            plugin_artifact_sha256=identity["plugin_artifact_sha256"],
            contract_version=identity["contract_version"],
        )
    output_start = plan.start_date
    published_window_started = False
    signals: list[Signal] = []
    selections: list[Any] = []
    decision_days: list[date] = []
    thesis_started = time.perf_counter()
    processed_days = 0
    _emit_signal_run_phase("thesis_loop_begin")
    for market_context in session:
        processed_days += 1
        decision_day = market_context.as_of_date
        if decision_day >= output_start and not published_window_started:
            begin = getattr(thesis, "begin_published_window", None)
            if callable(begin):
                begin()
            published_window_started = True
        eligible = view.members_on(decision_day)
        if st_facts is not None:
            eligible = tuple(
                listing_id
                for listing_id in eligible
                if not st_facts.is_st(listing_id, decision_day)
            )
        context = ThesisContext(
            market=market_context,
            features=None if series is None else series.slice(decision_day),
            eligible_listing_ids=eligible,
        )
        generate_decision = getattr(thesis, "generate_decision", None)
        batch = generate_decision(context) if callable(generate_decision) else None
        if batch is not None:
            if not isinstance(batch, DecisionBatch):
                raise SignalRunPreflightError(
                    f"thesis {spec.plugin_id} generate_decision returned "
                    f"{type(batch).__name__}, expected DecisionBatch"
                )
            day_signals = batch.signals
            if decision_day >= output_start:
                decision_days.append(decision_day)
                selections.extend(batch.selections)
        else:
            day_signals = thesis.generate_signals(context)
        for signal in day_signals:
            if signal.signal_date != decision_day:
                raise SignalRunPreflightError(
                    f"thesis {spec.plugin_id} dated a signal {signal.signal_date} "
                    f"on decision day {decision_day}"
                )
            if decision_day < output_start:
                continue  # warmup: state advanced, nothing published
            signals.append(signal)
        if processed_days % 50 == 0:
            _emit_signal_run_phase(
                "thesis_loop_progress",
                processed_days=processed_days,
                signal_count=len(signals),
                selection_row_count=len(selections),
                elapsed_ms=round((time.perf_counter() - thesis_started) * 1000, 3),
            )

    _emit_signal_run_phase(
        "thesis_loop_complete",
        processed_days=processed_days,
        output_decision_days=len(decision_days),
        signal_count=len(signals),
        selection_row_count=len(selections),
        elapsed_ms=round((time.perf_counter() - thesis_started) * 1000, 3),
    )
    _emit_signal_run_phase("strategy_record_build_begin")
    record = StrategyRunRecord(
        strategy_run_id=plan.strategy_run_id,
        experiment_id=plan.experiment_id,
        variant_id=plan.variant_id,
        plugin_id=spec.plugin_id,
        plugin_version=spec.plugin_version,
        strategy_repo_commit_hash=identity["strategy_repo_commit_hash"],
        plugin_artifact_sha256=identity["plugin_artifact_sha256"],
        contract_version=identity["contract_version"],
        identity_verification=verification,
        params=plan.params,
        param_schema_version=plan.param_schema_version,
        universe_listing_ids=plan.universe_listing_ids,
        universe_content_hash=plan.universe_content_hash,
        universe_dataset_id=plan.universe_dataset_id,
        universe_manifest=plan.universe_manifest,
        start_date=plan.start_date,
        end_date=plan.end_date,
        input_fingerprints=tuple(fingerprints),
        exit_policy=plan.exit_policy,
        warmup_days=plan.warmup_days,
        price_convention="hfq" if plan.source_product == SOURCE_HFQ else "raw",
        backtest_runtime_version=nooshare_core.backtest.__version__,
        result_summary={
            "params_sha256": plan.params_sha256,
            "research_policy": plan.research_policy,
            "historical_signal_run_id": plan.historical_signal_run_id,
            "historical_signal_content_hash": plan.historical_signal_content_hash,
            "historical_decision_day": (
                None
                if plan.historical_decision_day is None
                else plan.historical_decision_day.isoformat()
            ),
            "research_plan": plan.research_plan,
            "research_plan_sha256": plan.research_plan_sha256,
            "identity_completeness": plan.identity_completeness,
            # Detector census (triggers vs confirmations) is thesis-owned evidence;
            # persisted verbatim so the lead/lag analysis needs no rerun.
            "thesis_state": (
                thesis.state_snapshot() if hasattr(thesis, "state_snapshot") else None
            ),
        },
    )
    phase_started = time.perf_counter()
    _emit_signal_run_phase("strategy_identity_validation_begin")
    validate_identity(record)
    _emit_signal_run_phase(
        "strategy_identity_validation_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
    )
    phase_started = time.perf_counter()
    _emit_signal_run_phase("signal_validation_begin", signal_count=len(signals))
    ordered = validate_signals(
        signals,
        record,
        universe=view,
        selections=tuple(selections),
        decision_days=tuple(decision_days),
    )
    _emit_signal_run_phase(
        "signal_validation_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        ordered_signal_count=len(ordered),
    )
    phase_started = time.perf_counter()
    _emit_signal_run_phase("signal_dataset_build_begin")
    dataset = build_dataset_ref(
        ordered, record, selections=tuple(selections), decision_days=tuple(decision_days)
    )
    _emit_signal_run_phase(
        "signal_dataset_build_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        signal_count=dataset.row_count,
        selection_row_count=dataset.selection_row_count,
        decision_day_count=dataset.decision_day_count,
    )
    phase_started = time.perf_counter()
    _emit_signal_run_phase(
        "strategy_persist_begin",
        signal_count=len(ordered),
        selection_row_count=len(selections),
        decision_day_count=len(decision_days),
    )
    persist_strategy_run(
        request.db_url,
        record=record,
        signals=ordered,
        dataset=dataset,
        selections=tuple(selections),
        decision_days=tuple(decision_days),
    )
    _emit_signal_run_phase(
        "strategy_persist_complete",
        elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
        signal_count=dataset.row_count,
    )

    state_snapshot = getattr(thesis, "state_snapshot", None)
    return SignalRunResult(
        plan=plan,
        content_hash=dataset.content_hash,
        schema_version=dataset.schema_version,
        row_count=dataset.row_count,
        ordering=dataset.ordering,
        signal_count=dataset.row_count,
        entry_count=dataset.entry_count,
        exit_count=dataset.exit_count,
        selection_row_count=dataset.selection_row_count,
        decision_day_count=dataset.decision_day_count,
        listing_ids=dataset.listing_ids,
        first_signal_date=dataset.first_signal_date,
        last_signal_date=dataset.last_signal_date,
        input_fingerprints=tuple(fingerprints),
        identity_verification=verification,
        strategy_repo_commit_hash=identity["strategy_repo_commit_hash"],
        plugin_artifact_sha256=identity["plugin_artifact_sha256"],
        thesis_state=state_snapshot() if callable(state_snapshot) else {},
        universe_coverage=universe_coverage,
    )


def _open_session(
    request: SignalRunRequest,
    runtime_universe: Universe,
    *,
    calendar_start: date | None = None,
):
    """Open the market session through Backtest's public API — the only clock.

    ``calendar_start`` is the earliest trading-calendar date the restored
    Strategy state still needs; the Host loads the official calendar from at
    least that date without widening the market-data window.
    """
    if len(runtime_universe) == 1:
        return open_market_session(
            request.db_url,
            runtime_universe.listing_ids[0],
            request.start_date,
            request.end_date,
            request.source_product,
            warmup_days=request.warmup_days,
            calendar_start=calendar_start,
        )
    return open_multi_market_session(
        request.db_url,
        runtime_universe,
        request.start_date,
        request.end_date,
        request.source_product,
        warmup_days=request.warmup_days,
        calendar_start=calendar_start,
    )


def _check_warmup(session: Any, warmup_days: int) -> None:
    """Refuse a run whose warmup was silently shortened by missing history.

    Count the half-open interval [warmup_start_date, start_date). The output
    start may be a weekend or market holiday, so the first published decision
    can occur after start_date; that must not subtract the first warmup day.
    """
    if warmup_days <= 0:
        return
    achieved = session.trading_days_between(
        session.warmup_start_date - timedelta(days=1),
        session.start_date - timedelta(days=1),
    )
    if achieved < warmup_days:
        raise SignalRunPreflightError(
            f"requested {warmup_days} warmup trading days but only {achieved} "
            f"exist before {session.start_date}; lower --warmup-days or move "
            "--start later"
        )


def _read_features(
    db_url: str,
    params: Any,
    runtime_universe: Universe,
    *,
    driven_start: date,
    end_date: date,
    request: SignalRunRequest,
) -> FeatureSeries | FeatureSeriesSet | None:
    """Read declared feature inputs from one immutable database snapshot."""
    request_set_factory = getattr(params, "feature_request_set", None)
    if callable(request_set_factory):
        request_set = request_set_factory(runtime_universe, driven_start, end_date)
        if request_set is None:
            return None
        request_set = _bind_cpo_feature_identity(request_set, request)
        series_set = FeatureReader(db_url).read_many(request_set)
        for series in series_set.series:
            if series.valid_value_count == 0:
                request = series.request
                raise SignalRunPreflightError(
                    f"no {request.column} rows in {request.product} for "
                    f"{len(request.listing_ids)} listing(s) in "
                    f"[{request.start_date}, {request.end_date}]"
                    + (
                        f" at period={request.period}"
                        if request.period is not None
                        else ""
                    )
                )
        return series_set

    feature_request = params.feature_request(
        runtime_universe, driven_start, end_date
    )
    if feature_request is None:
        return None
    feature_set = _bind_cpo_feature_identity(
        FeatureRequestSet((feature_request,)), request
    )
    feature_request = feature_set.requests[0]
    series = FeatureReader(db_url).read(feature_request)
    if series.valid_value_count == 0:
        raise SignalRunPreflightError(
            f"no {feature_request.column} rows in {feature_request.product} for "
            f"{len(feature_request.listing_ids)} listing(s) in "
            f"[{feature_request.start_date}, {feature_request.end_date}]"
            + (
                f" at period={feature_request.period}"
                if feature_request.period is not None
                else ""
            )
        )
    return series


__all__ = [
    "EXIT_POLICIES",
    "SignalRunPlan",
    "SignalRunPreflightError",
    "SignalRunRequest",
    "SignalRunResult",
    "generate_signal_run",
    "plan_signal_run",
]
