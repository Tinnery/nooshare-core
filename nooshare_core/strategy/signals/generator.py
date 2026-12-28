"""Public Signal generation entry point for Strategy Provider."""

from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from datetime import date
from typing import Any

from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.strategy.artifacts.build import PluginArtifact, build_plugin_artifact
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunPlan,
    SignalRunRequest,
    SignalRunResult,
    generate_signal_run,
    plan_signal_run,
)
from nooshare_core.strategy.theses.catalog import resolve as resolve_thesis


def _as_date(value: date | str) -> date:
    return value if isinstance(value, date) else date.fromisoformat(value)


def generate_signals(
    *,
    thesis: str,
    start_date: date | str,
    end_date: date | str,
    db_url: str | None = None,
    params: Mapping[str, Any] | None = None,
    universe_dataset_id: str | None = None,
    universe: Any = None,
    variant_id: str | None = None,
    historical_signal_run_id: str | None = None,
    strategy_run_id: str | None = None,
    warmup_days: int = 0,
    exit_policy: str | None = None,
    st_policy: str | None = None,
    source_product: str | None = None,
    feature_producer_run_id: str | None = None,
    feature_version: str | None = None,
    feature_source_fingerprint: str | None = None,
    artifact: PluginArtifact | None = None,
    strategy_repo_commit_hash: str | None = None,
    plugin_artifact_sha256: str | None = None,
    contract_version: str | None = None,
    dry_run: bool = False,
    require_clean_tree: bool = False,
) -> SignalRunPlan | SignalRunResult:
    """Generate and publish one immutable Signal Dataset via GenerateSignalRun."""
    from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ

    resolved_db_url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    spec = resolve_thesis(thesis)
    if artifact is None and not (
        strategy_repo_commit_hash and plugin_artifact_sha256 and contract_version
    ):
        artifact = build_plugin_artifact(
            spec.plugin_id,
            spec.plugin_version,
            contract_version=PLUGIN_CONTRACT_VERSION,
            output_dir=None,
            require_clean_tree=require_clean_tree,
        )
    request = SignalRunRequest(
        thesis_id=thesis,
        start_date=_as_date(start_date),
        end_date=_as_date(end_date),
        db_url=resolved_db_url,
        variant_id=variant_id,
        params=dict(params or {}),
        universe=universe,
        universe_dataset_id=universe_dataset_id,
        historical_signal_run_id=historical_signal_run_id,
        strategy_run_id=strategy_run_id or f"srun-{uuid.uuid4().hex[:12]}",
        warmup_days=warmup_days,
        exit_policy=exit_policy,
        st_policy=st_policy,
        source_product=source_product or SOURCE_HFQ,
        feature_producer_run_id=feature_producer_run_id,
        feature_version=feature_version,
        feature_source_fingerprint=feature_source_fingerprint,
        artifact=artifact,
        strategy_repo_commit_hash=strategy_repo_commit_hash,
        plugin_artifact_sha256=plugin_artifact_sha256,
        contract_version=contract_version,
    )
    if dry_run:
        return plan_signal_run(request)
    return generate_signal_run(request)


__all__ = ["generate_signals"]
