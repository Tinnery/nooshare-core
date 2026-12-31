"""Portfolio Backtest Task — the formal Host entry for the PG Signal Dataset path.

Task layer (CLI → Task → Unit): orchestrates the Units that already own the
semantics and adds none of its own.

    PgSignalDatasetReader  read + Preflight (StrategyRun id / schema / hash /
                           contract identity)
    plugin_artifact        optional: verify + load the pinned Plugin Artifact
                           (contract v3) and refuse anything unverifiable
    market_loader          dual sealed clocks (HFQ research, Raw execution) and
                           point-in-time listing identity / ST intervals
    CanonicalPortfolioRunner  the canonical execution kernel via the adapter
    validation             independent accounting checks recomputed from events
    execution_facts        atomic, insert-only publication of the whole chain

Unlike the local JSON/JSONL tasks, this Task talks to PostgreSQL: the cross-repo
handoff artifact (``strategy_lab.signal_dataset``) and Backtest's own result
tables (``backtest.*``) live there. It never writes ``strategy_lab.*``.

Exit semantics are the CLI's concern; this Task returns a structured outcome and
raises the errors that carry meaning (Preflight rejection, run-id conflict).
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.rules import RuleSet
from nooshare_core.backtest.historical_runtime.corporate_actions import load_corporate_actions
from nooshare_core.backtest.historical_runtime.evidence_bundle import (
    EvidenceItem,
    EvidenceItemName,
    InputEvidenceBundle,
)
from nooshare_core.backtest.historical_runtime.execution_facts import FactCounts, publish_run
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    AllocationPolicy,
    CanonicalPortfolioRunner,
    EqualWeightAllocation,
    FixedCashAllocation,
    FixedFractionAllocation,
    FixedSharesAllocation,
    KernelExecutionConfig,
)
from nooshare_core.backtest.historical_runtime.limit_rules import LIMIT_RULE_POLICIES
from nooshare_core.backtest.historical_runtime.manifest import RunManifest
from nooshare_core.backtest.historical_runtime.market_loader import (
    load_dual_universe_clocks,
    load_limit_rules,
    load_listing_identities,
    load_trading_status,
)
from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader
from nooshare_core.backtest.historical_runtime.plugin_artifact import (
    ArtifactPreflightError,
    LoadedPlugin,
    load_pinned_plugin,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.historical_runtime.validation import validate_result

ALLOCATION_SPECS = ("fixed-shares", "fixed-fraction", "fixed-cash")

# A position the frozen dataset never exits has no strategy-defined fate. The
# Host may not invent one: the caller must say which policy applies.
#   signal-exits      the frozen dataset's EXIT signals are the exit rule;
#   hold-to-end       explicit buy-and-hold;
#   manage_positions  the pinned portfolio-aware plugin's EXIT intents are the
#                     exit rule (dataset EXIT signals still execute). Requires
#                     a verified plugin artifact; refused without one.
EXIT_POLICIES = ("signal-exits", "hold-to-end", "manage_positions")


class AllocationSpecError(ValueError):
    """The allocation specification is missing, malformed or not a number."""


class LimitPolicyError(ValueError):
    """The price-limit rule policy is missing or not one of the declared values."""


class PreflightErrorLocal(Exception):
    """Task-level rejection: the consumed dataset cannot drive a run."""


class ExitPolicyError(ValueError):
    """The requested exit policy is missing, unknown, or impossible for the data."""


class PluginArtifactSpecError(ValueError):
    """The plugin artifact reference is incomplete (path without entry point, ...)."""


def attach_plugin_artifact_evidence(
    manifest: RunManifest,
    loaded: LoadedPlugin,
) -> None:
    """Embed the verified artifact bytes in the manifest's Evidence Bundle.

    Before this the bundle holds the artifact as a digest-only reference, so the
    run is LIMITED. The bytes embedded here are re-hashed and compared with the
    digest the StrategyRun pinned (the same digest the loader verified); a
    file that changed in between is rejected rather than frozen. The replay
    level is then re-derived from the bundle — never asserted.
    """
    raw = loaded.artifact_path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != loaded.artifact_sha256:
        raise ArtifactPreflightError(
            f"plugin artifact {loaded.artifact_path.name} changed after loading: "
            f"loaded={loaded.artifact_sha256[:12]} now={actual[:12]}"
        )
    bundle = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle or {})
    if not bundle.plugin_driven:
        raise ArtifactPreflightError(
            "cannot attach plugin artifact evidence to a run the plugin did not drive"
        )
    item = EvidenceItem.embed(
        EvidenceItemName.PLUGIN_ARTIFACT,
        source_ref=(
            f"plugin artifact {loaded.artifact_path.name} "
            f"(strategy_run {manifest.strategy_run_ref.strategy_run_id})"
        ),
        schema_version=f"wheel/{loaded.wheel_name}/{loaded.wheel_version}",
        rows=[
            {
                **loaded.identity(),
                "wheel_sha256": actual,
                "wheel_bytes_b64": base64.b64encode(raw).decode("ascii"),
            }
        ],
        date_range=(manifest.start_date, manifest.end_date),
    )
    bundle = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle or {})
    bundle = bundle.with_item(item)
    manifest.input_evidence_bundle = bundle.to_dict()
    manifest.replayability = bundle.replayability()


def resolve_exit_policy(
    dataset: object,
    policy: str | None,
    *,
    plugin_loaded: bool = False,
    default: str | None = None,
) -> str:
    """Decide how un-exited positions behave — explicitly, never by default.

    ``signal-exits``  the dataset's EXIT signals are the only exit rule; an
                      entry the strategy never exits is held to the end.
    ``hold-to-end``   the run is an explicit buy-and-hold; dataset EXIT signals,
                      if any, are still executed (they are frozen facts), but
                      no plugin ``manage_positions`` is called.
    ``manage_positions``  the pinned portfolio-aware plugin's EXIT intents are
                          the exit rule. Only legal with a verified plugin
                          artifact; ``plugin_loaded`` records that one was.

    The resolved policy is the single switch that decides whether the plugin
    is handed to the execution kernel at all: loading an artifact and calling
    it are two different acts, and only ``manage_positions`` permits the second.

    With no policy given: a pinned portfolio-aware plugin means the caller
    asked for it, so the policy is ``manage_positions``; otherwise a dataset
    with EXIT signals resolves to ``signal-exits``; otherwise ``default`` if
    the caller supplied one for its dataset type; otherwise the dataset is
    rejected — holding to the end would be an un-reviewed default, and the
    Host does not invent exit rules.
    """
    from nooshare_core.backtest.historical_runtime.models import SignalAction

    has_exit = any(
        signal.action == SignalAction.EXIT for signal in dataset.signals  # type: ignore[attr-defined]
    )
    if policy is None:
        if plugin_loaded:
            return "manage_positions"
        if has_exit:
            return "signal-exits"
        if default is not None:
            return default
        raise ExitPolicyError(
            "the dataset contains no EXIT signal: 'hold-to-end' would be an "
            "implicit default. Pass --exit-policy hold-to-end explicitly, "
            "publish a strategy that emits EXIT signals, or pin a "
            "portfolio-aware plugin artifact (--plugin-artifact)."
        )
    if policy not in EXIT_POLICIES:
        raise ExitPolicyError(
            f"unknown exit policy {policy!r}; expected one of {', '.join(EXIT_POLICIES)}"
        )
    if policy == "signal-exits" and not has_exit:
        raise ExitPolicyError(
            "exit policy signal-exits requires at least one EXIT signal in the dataset"
        )
    if policy == "manage_positions" and not plugin_loaded:
        raise ExitPolicyError(
            "exit policy manage_positions requires a verified portfolio-aware "
            "plugin artifact (--plugin-artifact with --plugin-entry-point)"
        )
    return policy


def parse_allocation(spec: str | None) -> AllocationPolicy:
    """Parse an explicit allocation policy — there is no default.

    ``fixed-shares:100``    absolute share target per ENTRY (lot multiple)
    ``fixed-fraction:0.05`` fraction of decision-time equity per ENTRY
    ``fixed-cash:20000``    absolute cash amount per ENTRY

    Portfolio Backtest without an explicit allocation path is rejected rather
    than silently equal-weighted or silently fixed-percentage.
    """
    if not spec:
        raise AllocationSpecError(
            "an explicit allocation policy is required; "
            f"one of {', '.join(ALLOCATION_SPECS)}:<value>"
        )
    policy, _, raw_value = spec.partition(":")
    if not raw_value:
        raise AllocationSpecError(f"allocation {spec!r} is missing its value")
    try:
        value = Decimal(raw_value)
    except InvalidOperation as exc:
        raise AllocationSpecError(
            f"allocation value {raw_value!r} is not a number"
        ) from exc
    if policy == "fixed-shares":
        if not value.is_finite() or value != value.to_integral_value():
            raise AllocationSpecError(
                "fixed-shares allocation must be a finite whole number of shares"
            )
        return FixedSharesAllocation(int(value))
    if policy == "fixed-fraction":
        return FixedFractionAllocation(value)
    if policy == "fixed-cash":
        return FixedCashAllocation(value)
    raise AllocationSpecError(
        f"unknown allocation policy {policy!r}; one of {', '.join(ALLOCATION_SPECS)}"
    )


@dataclass(frozen=True)
class PortfolioBacktestOutcome:
    """Everything a caller needs to report or act on one published run."""

    backtest_run_id: str
    strategy_run_id: str
    dataset_content_hash: str
    publication: str  # published | duplicate
    validation_passed: bool
    failed_checks: tuple[str, ...]
    manifest: RunManifest
    counts: FactCounts
    # Values from the canonical engine that produced the persisted equity/fill
    # facts. Keep the outcome immutable; do not infer them from the manifest.
    performance_metrics: tuple[tuple[str, float], ...] = ()

    def summary(self) -> str:
        manifest = self.manifest
        metrics = dict(self.performance_metrics)
        metric_keys = (
            "total_return",
            "annualized_return",
            "max_drawdown",
            "annualized_volatility",
            "sharpe_ratio",
            "turnover",
            "annualized_turnover",
            "trading_days",
            "equity_samples",
        )
        metric_lines = [
            f"{key}={metrics[key]:.6f}"
            for key in metric_keys
            if key in metrics
        ]
        performance = (
            "performance_metrics:\\n" + "\\n".join(metric_lines) + "\\n"
            if metric_lines
            else ""
        )
        return (
            f"backtest_run_id: {self.backtest_run_id}\\n"
            f"strategy_run_id: {self.strategy_run_id}\\n"
            f"dataset_content_hash: {self.dataset_content_hash}\\n"
            f"publication: {self.publication}\\n"
            f"execution_engine: {manifest.execution_engine}\\n"
            f"replayability: {manifest.replayability.value}\\n"
            f"input_separation: {manifest.input_separation}\\n"
            f"universe: size={manifest.universe_size} tag={manifest.universe_tag}\\n"
            f"signals={manifest.signal_count} orders={manifest.order_count} "
            f"fills={manifest.fill_count} trades={manifest.trade_count} "
            f"rejected={manifest.rejected_count}\\n"
            f"final_cash={manifest.final_cash} final_equity={manifest.final_equity}\\n"
            f"{performance}"
            f"validation: {'PASS' if self.validation_passed else 'FAIL'}"
            + (f" ({', '.join(self.failed_checks)})" if self.failed_checks else "")
        )


def run_portfolio_backtest(
    db_url: str,
    strategy_run_id: str,
    *,
    backtest_run_id: str,
    initial_cash: Decimal,
    allocation: AllocationPolicy | str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    listing_ids: tuple[str, ...] | None = None,
    cost_model: CostModel | None = None,
    rules: RuleSet | None = None,
    exit_policy: str | None = None,
    limit_rule_policy: str = "strict",
    max_gap_up_pct: float | None = None,
    plugin_artifact_path: str | Path | None = None,
    plugin_entry_point: str | None = None,
) -> PortfolioBacktestOutcome:
    """Consume a published Signal Dataset and publish one immutable BacktestRun.

    The universe defaults to every listing in the dataset; passing ``listing_ids``
    narrows it, and signals outside it are rejected (never executed). The date
    window defaults to the dataset's own range — note that a signal decided on
    the last day of the window has no next official trading day to execute on and
    is reported as NO_NEXT_SESSION rather than silently dropped.

    ``max_gap_up_pct`` is an optional execution-layer buy gate: when set, a next-day
    BUY is refused if the Raw open exceeds the Raw pre_close by more than the
    threshold. ``None`` leaves the caller's ``rules`` object untouched, so a run
    without the flag is byte-for-byte identical to the pre-rule behaviour.

    Plugin Contract v3: with ``plugin_artifact_path`` (plus the mandatory
    ``plugin_entry_point``, ``package.module:Attribute``) the pinned artifact is
    verified against the StrategyRun's recorded digest / contract version /
    plugin identity BEFORE any market data is loaded. Whether its
    ``manage_positions`` is then called is decided by the resolved exit policy
    alone: only ``manage_positions`` hands the plugin to the canonical runner;
    ``signal-exits`` and ``hold-to-end`` never call it, even with an artifact
    loaded. A plugin-driven run has the verified artifact bytes and the
    StrategyRun parameters embedded in its Evidence Bundle, which is what lets
    the replay level become FULL. Without a called plugin the run is
    signal-only and unchanged.
    """
    reader = PgSignalDatasetReader(db_url)
    strategy_run_ref = reader.read_strategy_run_ref(strategy_run_id)
    dataset = reader.read(strategy_run_id)  # Preflight: id / schema / count / hash
    if (plugin_artifact_path is None) != (plugin_entry_point is None):
        raise PluginArtifactSpecError(
            "--plugin-artifact and --plugin-entry-point must be given together "
            "(pinned wheel path + 'package.module:Attribute')"
        )
    loaded: LoadedPlugin | None = None
    params: dict[str, object] | None = None
    if plugin_artifact_path is not None and plugin_entry_point is not None:
        params = reader.read_strategy_run_params(strategy_run_id)
        loaded = load_pinned_plugin(
            plugin_artifact_path,
            strategy_run_ref,
            entry_point=plugin_entry_point,
            params=params,
            require_portfolio_aware=True,
        )
    if dataset.decision_days:
        # The explicit selection snapshot drives target changes. Equal weight is
        # a Backtest allocation decision, not an ENTRY-sizing request, so an
        # event-mode allocation spec is refused rather than silently ignored.
        if isinstance(allocation, str) or (
            allocation is not None
            and not isinstance(allocation, EqualWeightAllocation)
        ):
            raise AllocationSpecError(
                "selection-snapshot datasets are equal-weighted by Backtest; "
                "pass no allocation to use EqualWeightAllocation"
            )
        policy = EqualWeightAllocation()
        # A selection snapshot carries its own target changes, so an un-exited
        # position's fate is "hold what the snapshot selects". That is the one
        # dataset-type default; everything else goes through the same Preflight
        # as event datasets — including the manage_positions-without-plugin
        # refusal, which the snapshot branch used to bypass.
        policy_exit = resolve_exit_policy(
            dataset,
            exit_policy,
            plugin_loaded=loaded is not None,
            default="hold-to-end",
        )
    else:
        if allocation is None:
            raise AllocationSpecError("an explicit allocation policy is required")
        policy = (
            parse_allocation(allocation)
            if isinstance(allocation, str)
            else allocation
        )
        policy_exit = resolve_exit_policy(
            dataset, exit_policy, plugin_loaded=loaded is not None
        )
    # Loading an artifact and calling it are different acts: the plugin reaches
    # the kernel only when the resolved exit policy is manage_positions.
    plugin = loaded.portfolio_plugin if policy_exit == "manage_positions" else None

    universe = Universe.of(listing_ids or dataset.listing_ids())
    dataset_range = dataset.date_range()
    start = start_date or (dataset_range[0] if dataset_range else None)
    end = end_date or (dataset_range[1] if dataset_range else None)
    if start is None or end is None:
        raise PreflightErrorLocal(
            f"strategy_run {strategy_run_id!r} has an empty Signal Dataset; "
            "nothing to execute"
        )

    research_clock, execution_clock = load_dual_universe_clocks(
        db_url, universe, start, end
    )
    if limit_rule_policy not in LIMIT_RULE_POLICIES:
        raise LimitPolicyError(
            f"unknown limit_rule_policy {limit_rule_policy!r}; "
            f"expected one of {', '.join(LIMIT_RULE_POLICIES)}"
        )
    identities = load_listing_identities(db_url, universe.listing_ids, start, end)
    limit_facts = load_limit_rules(db_url, universe.listing_ids, start, end)
    suspension_facts = load_trading_status(db_url, universe.listing_ids, start, end)
    corporate_actions = load_corporate_actions(db_url, universe.listing_ids, start, end)

    runner = CanonicalPortfolioRunner(
        clock=research_clock,
        universe=universe,
        initial_cash=Decimal(initial_cash),
        backtest_run_id=backtest_run_id,
        config=KernelExecutionConfig(
            allocation=policy,
            cost_model=cost_model if cost_model is not None else CostModel(),
            rules=(
                replace(rules or RuleSet(), max_gap_up_pct=max_gap_up_pct)
                if max_gap_up_pct is not None
                else (rules if rules is not None else RuleSet())
            ),
            identity_resolver=identities,
            limit_facts=limit_facts,
            limit_rule_policy=limit_rule_policy,
            suspension_facts=suspension_facts,
            corporate_actions=tuple(corporate_actions),
            exit_policy=policy_exit,
        ),
        raw_execution_clock=execution_clock,
    )
    manifest = runner.run(
        dataset,
        start,
        end,
        strategy_run_ref=strategy_run_ref,
        plugin=plugin,
        strategy_run_params=params if plugin is not None else None,
    )
    result = runner.result
    assert result is not None  # set by run(); keeps mypy honest without a branch
    if plugin is not None:
        assert loaded is not None and params is not None  # set when policy_exit == manage_positions
        attach_plugin_artifact_evidence(manifest, loaded)

    if manifest.final_cash is None or manifest.final_equity is None:
        raise PreflightErrorLocal(
            f"run {backtest_run_id} produced no final account state; "
            "refusing to publish an incomplete result"
        )
    checks = validate_result(
        result,
        initial_cash=manifest.initial_cash,
        final_cash=manifest.final_cash,
        final_equity=manifest.final_equity,
    )
    publication, counts = publish_run(
        db_url,
        runner.build_backtest_run(manifest),
        manifest,
        result,
        checks,
        initial_cash=manifest.initial_cash,
    )
    failed = tuple(c.check_id for c in checks if not c.passed)
    return PortfolioBacktestOutcome(
        backtest_run_id=backtest_run_id,
        strategy_run_id=strategy_run_id,
        dataset_content_hash=dataset.content_hash(),
        publication=publication.outcome,
        validation_passed=not failed,
        failed_checks=failed,
        manifest=manifest,
        counts=counts,
        performance_metrics=tuple(sorted(result.metrics.items())),
    )


__all__ = [
    "ALLOCATION_SPECS",
    "AllocationSpecError",
    "EXIT_POLICIES",
    "PortfolioBacktestOutcome",
    "PluginArtifactSpecError",
    "PreflightErrorLocal",
    "attach_plugin_artifact_evidence",
    "parse_allocation",
    "resolve_exit_policy",
    "run_portfolio_backtest",
]
