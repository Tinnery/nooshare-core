"""PostgreSQL persistence for the P0 Host (Psycopg 3).

Two responsibilities, both strictly scoped by the matrix.md §4 boundary:

  * PgSignalDatasetReader — READ-ONLY consumer of strategy_lab.signal_dataset /
    strategy_lab.strategy_run. It reconstructs the immutable SignalDataset and
    verifies StrategyRun identity + schema version + row count + content hash
    BEFORE handing it to the Host (Preflight). It never writes strategy_lab.

  * write_backtest_run — writes Backtest's OWN backtest.backtest_run and
    backtest.run_manifest rows. Backtest never writes strategy_lab.

Content-hash agreement across repos is guaranteed because the Strategy writer
imports the SAME ``dataset_content_hash`` / ``canonical_signal`` from
nooshare_core.backtest.historical_runtime.signal_dataset (strategy -> backtest is the only allowed
dependency direction).

P0 constraint: ``listing_id`` is a Marketdata Listing UUID (text form here), and
P0 signals carry ``score = NULL`` so the float<->NUMERIC round-trip cannot perturb
the content hash.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from nooshare_core.warehouse.repositories.backtest import strategy_run_queries as queries
from nooshare_core.warehouse.repositories.backtest.backtest_persistence import (
    RunRecordConflictError,
    publish_backtest_run_bundle,
)

from nooshare_core.backtest.historical_runtime.manifest import RunManifest, result_content_hash
from nooshare_core.backtest.historical_runtime.models import (
    BacktestRun,
    Signal,
    SignalAction,
    StrategyRunRef,
)
from nooshare_core.backtest.historical_runtime.runner import PreflightError
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION,
    SIGNAL_DATASET_SCHEMA_VERSION_V2,
    Selection,
    SignalDataset,
)
from nooshare_core.backtest.historical_runtime.universe import Universe

CPO_EVENT_PLUGIN_IDS = frozenset({"change-point-onset", "zscore-activity-price"})
_CPO_EVENT_EVIDENCE_SCHEMA = "cpo-event-evidence-v1"
_STAGE_PLUGIN = "zscore-activity-price"
_STAGE_ARMS = frozenset({"Z", "ZA", "ZP", "ZAP", "AP"})
_LEGACY_ARMS = frozenset({"A", "B", "C", "D", "E", "F", "G", "H"})
_CPO_FEATURE_PRODUCT = "indicators.listing_change_point_features"
_DIGEST_FIELDS = ("event_evidence_sha256", "canonical_evidence_sha256")
_RECORD_CATEGORIES = frozenset(
    {"stage", "terminal", "diagnostic", "suppressed", "boundary", "open_chain"}
)
_STAGE_NAMES = ("Z_CANDIDATE", "ACTIVITY_ONSET", "PRICE_CONFIRMATION")
_STAGE_EVENT_TYPES = frozenset(_STAGE_NAMES)
_TERMINAL_EVENT_TYPES = frozenset(
    {
        "PRICE_CONFIRMED",
        "ACTIVITY_ONSET",
        "Z_ENTRY",
        "ACTIVITY_TIMEOUT",
        "PRICE_TIMEOUT",
        "OPPOSING_PRICE_EVENT",
        "DATA_BLOCKED",
    }
)
_TERMINAL_STATE_NAMES = (
    "PRICE_CONFIRMED",
    "ACTIVITY_ONSET",
    "Z_ENTRY",
    "ACTIVITY_TIMEOUT",
    "PRICE_TIMEOUT",
    "OPPOSING_PRICE_EVENT",
    "DATA_BLOCKED",
)
_DIAGNOSTIC_EVENT_TYPES = frozenset(
    {
        "PRICE_CROSSING_BEFORE_ONSET",
        "SAME_DAY_ACTIVITY_CROSSING",
        "REPEATED_ACTIVITY_CROSSING",
        "SAME_DAY_PRICE_CROSSING",
        "OPPOSING_PRICE_CROSSING",
        "ACTIVITY_CROSSING_WITHOUT_OPEN_CHAIN",
        "PRICE_CROSSING_WITHOUT_OPEN_CHAIN",
        "CHAIN_DATA_BLOCKED",
    }
)
_SUPPRESSED_EVENT_TYPES = frozenset(
    {"SUPPRESSED_Z_CANDIDATE", "SUPPRESSED_ACTIVITY_ONSET"}
)


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _canonical_sha256(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _parse_date(value: object, label: str) -> date:
    if not isinstance(value, str):
        raise PreflightError(f"{label} must be an ISO date string, got {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise PreflightError(f"{label} is not a valid ISO date: {value!r}") from exc
    if parsed.isoformat() != value:
        raise PreflightError(f"{label} is not canonical ISO date: {value!r}")
    return parsed


def _require_mapping(
    parent: dict[str, object], key: str, context: str
) -> dict[str, object]:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise PreflightError(f"{context}.{key} is missing or not an object")
    return value


def _require_nonempty_str(parent: dict[str, object], key: str, context: str) -> str:
    value = parent.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PreflightError(f"{context}.{key} is missing or empty")
    return value


def _validate_input_fingerprints(
    evidence: dict[str, object],
    run_fingerprints: tuple[dict[str, object], ...],
    *,
    require_feature_product: bool,
) -> None:
    raw = evidence.get("input_fingerprints")
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        raise PreflightError("Strategy event evidence input_fingerprints must be a list of objects")
    if raw != list(run_fingerprints):
        raise PreflightError(
            "Strategy event evidence input_fingerprints do not match StrategyRun input_fingerprints"
        )
    if not require_feature_product:
        return
    feature_rows = [
        item
        for item in raw
        if item.get("source_product") == _CPO_FEATURE_PRODUCT
        or item.get("product") == _CPO_FEATURE_PRODUCT
    ]
    if not feature_rows:
        raise PreflightError(
            "CPO Strategy event evidence has no frozen CPO feature input fingerprint"
        )
    for item in feature_rows:
        producer = item.get("producer_run_id")
        if not isinstance(producer, str):
            raise PreflightError("CPO feature fingerprint is missing producer_run_id")
        try:
            uuid.UUID(producer)
        except ValueError as exc:
            raise PreflightError(
                f"CPO feature fingerprint producer_run_id is not a UUID: {producer!r}"
            ) from exc
        version = item.get("feature_version")
        if not isinstance(version, str) or not version.strip():
            raise PreflightError("CPO feature fingerprint is missing feature_version")
        if not _is_sha256(item.get("source_fingerprint")):
            raise PreflightError(
                "CPO feature fingerprint source_fingerprint must be a lowercase SHA-256"
            )
        if not _is_sha256(item.get("content_hash")):
            raise PreflightError(
                "CPO feature fingerprint content_hash must be a lowercase SHA-256"
            )


@dataclass(frozen=True)
class StrategyRunEventEvidence:
    """Immutable event ledger read from a completed StrategyRun result_summary."""

    strategy_run_id: str
    plugin_id: str
    plugin_version: str
    event_evidence: dict[str, object]
    input_fingerprints: tuple[dict[str, object], ...]
    params: dict[str, object] = field(default_factory=dict)
    universe_manifest: dict[str, object] = field(default_factory=dict)
    universe_dataset_id: str | None = None
    universe_membership_hash: str | None = None
    universe_listing_ids: tuple[str, ...] = ()
    universe_intervals: tuple[tuple[str, str, str | None], ...] = ()
    universe_start_date: date | None = None
    universe_end_date: date | None = None
    universe_tag: str | None = None
    experiment_id: str | None = None
    variant_id: str | None = None
    strategy_repo_commit_hash: str | None = None
    plugin_artifact_sha256: str | None = None
    contract_version: str | None = None

    def universe_contains(self, listing_id: str, day: date) -> bool:
        """Whether a listing is a frozen-universe member on an event date."""
        if self.universe_dataset_id is not None:
            if self.universe_start_date is None or self.universe_end_date is None:
                raise PreflightError("frozen UniverseDataset has no coverage range")
            if not self.universe_start_date <= day <= self.universe_end_date:
                raise PreflightError(
                    f"event date {day} lies outside frozen UniverseDataset coverage "
                    f"[{self.universe_start_date}, {self.universe_end_date}]"
                )
            for item_listing, valid_from, valid_to in self.universe_intervals:
                if item_listing != listing_id:
                    continue
                start = date.fromisoformat(valid_from)
                end = None if valid_to is None else date.fromisoformat(valid_to)
                if start <= day and (end is None or day < end):
                    return True
            return False
        return listing_id in self.universe_listing_ids


class PgSignalDatasetReader:
    """Read-only Signal Dataset consumer backed by PostgreSQL."""

    def __init__(self, db_url: str) -> None:
        self.db_url = db_url

    def read_strategy_run_ref(self, strategy_run_id: str) -> StrategyRunRef:
        row = queries.read_strategy_run_ref_row(self.db_url, strategy_run_id)
        if row is None:
            raise PreflightError(f"strategy_run {strategy_run_id!r} not found")
        return StrategyRunRef(
            strategy_run_id=strategy_run_id,
            schema_version=row[0],
            content_hash=row[1],
            plugin_artifact_hash=row[2],
            strategy_repo_commit=row[3],
            # Plugin Contract identity (contract v3 Preflight). The columns are
            # NOT NULL on strategy_lab.strategy_run; a NULL here means an older
            # schema, and an unknown contract identity is not loadable — the
            # artifact Preflight refuses it rather than guessing a version.
            contract_version=row[4],
            plugin_id=row[5],
            plugin_version=row[6],
        )

    def read_strategy_run_event_evidence(
        self, strategy_run_id: str
    ) -> StrategyRunEventEvidence | None:
        """Read CPO event evidence from the immutable StrategyRun header.

        The raw per-event ledger is frozen inside result_summary.thesis_state.
        Non-CPO StrategyRuns return None; a CPO StrategyRun without the new
        evidence contract fails closed rather than falling back to Signal rows.
        """
        row = queries.read_strategy_run_event_header_row(self.db_url, strategy_run_id)
        if row is None:
            raise PreflightError(f"strategy_run {strategy_run_id!r} not found")
        if len(row) >= 13:
            (
                plugin_id,
                plugin_version,
                status,
                result_summary,
                input_fingerprints,
                params,
                universe,
                universe_dataset_id,
                experiment_id,
                variant_id,
                strategy_repo_commit_hash,
                plugin_artifact_sha256,
                contract_version,
            ) = row[:13]
            full_row = True
        else:
            plugin_id, plugin_version, status, result_summary, input_fingerprints = row[:5]
            params = {}
            universe = {}
            universe_dataset_id = None
            experiment_id = variant_id = None
            strategy_repo_commit_hash = plugin_artifact_sha256 = contract_version = None
            full_row = False

        if plugin_id not in CPO_EVENT_PLUGIN_IDS:
            return None
        if status != "COMPLETED":
            raise PreflightError(
                f"CPO StrategyRun {strategy_run_id!r} is not COMPLETED (status={status!r})"
            )
        summary = result_summary if isinstance(result_summary, dict) else {}
        thesis_state = summary.get("thesis_state")
        thesis_state = thesis_state if isinstance(thesis_state, dict) else {}
        evidence = thesis_state.get("event_evidence")
        if not isinstance(evidence, dict):
            raise PreflightError(
                f"CPO StrategyRun {strategy_run_id!r} has no frozen thesis_state.event_evidence"
            )
        if evidence.get("schema_version") != _CPO_EVENT_EVIDENCE_SCHEMA:
            raise PreflightError(
                f"unsupported CPO event evidence schema {evidence.get('schema_version')!r}"
            )
        fingerprints = tuple(
            item for item in (input_fingerprints or []) if isinstance(item, dict)
        )
        if len(fingerprints) != len(input_fingerprints or []):
            raise PreflightError(
                "StrategyRun input_fingerprints contains a non-object entry"
            )
        if evidence.get("strategy_family") != plugin_id:
            raise PreflightError(
                f"Strategy event family {evidence.get('strategy_family')!r} "
                f"does not match StrategyRun plugin {plugin_id!r}"
            )
        if evidence.get("plugin_id") is not None and evidence.get("plugin_id") != plugin_id:
            raise PreflightError(
                "Strategy event evidence plugin_id does not match StrategyRun"
            )
        if evidence.get("plugin_version") is not None and (
            evidence.get("plugin_version") != plugin_version
        ):
            raise PreflightError(
                "Strategy event evidence plugin_version does not match StrategyRun"
            )
        if evidence.get("strategy_run_id") is not None and (
            evidence.get("strategy_run_id") != strategy_run_id
        ):
            raise PreflightError(
                "Strategy event evidence strategy_run_id does not match StrategyRun"
            )
        if plugin_id == _STAGE_PLUGIN:
            if not full_row:
                raise PreflightError(
                    "StrategyRun identity columns are required for CPO stage evaluation"
                )
            return self._validated_stage_evidence(
                strategy_run_id=strategy_run_id,
                plugin_id=plugin_id,
                plugin_version=plugin_version,
                summary=summary,
                evidence=evidence,
                fingerprints=fingerprints,
                run_params=params if isinstance(params, dict) else {},
                run_universe=universe if isinstance(universe, dict) else {},
                run_universe_dataset_id=universe_dataset_id,
                run_experiment_id=experiment_id,
                run_variant_id=variant_id,
                run_commit=strategy_repo_commit_hash,
                run_artifact=plugin_artifact_sha256,
                run_contract=contract_version,
            )
        self._validate_legacy_evidence(
            strategy_run_id=strategy_run_id,
            plugin_id=plugin_id,
            plugin_version=plugin_version,
            evidence=evidence,
            full_row=full_row,
            run_params=params if isinstance(params, dict) else {},
            run_universe=universe if isinstance(universe, dict) else {},
            run_universe_dataset_id=universe_dataset_id,
            run_commit=strategy_repo_commit_hash,
            run_artifact=plugin_artifact_sha256,
            run_contract=contract_version,
        )
        return StrategyRunEventEvidence(
            strategy_run_id=strategy_run_id,
            plugin_id=plugin_id,
            plugin_version=plugin_version,
            event_evidence=evidence,
            input_fingerprints=fingerprints,
        )

    def _validated_stage_evidence(
        self,
        *,
        strategy_run_id: str,
        plugin_id: str,
        plugin_version: str,
        summary: dict[str, object],
        evidence: dict[str, object],
        fingerprints: tuple[dict[str, object], ...],
        run_params: dict[str, object],
        run_universe: dict[str, object],
        run_universe_dataset_id: object,
        run_experiment_id: str | None,
        run_variant_id: str | None,
        run_commit: str | None,
        run_artifact: str | None,
        run_contract: str | None,
    ) -> StrategyRunEventEvidence:
        context = "event_evidence"
        required = (
            "schema_version",
            "strategy_family",
            "strategy_run_id",
            "plugin_id",
            "plugin_version",
            "arm",
            "params",
            "params_sha256",
            "experiment_id",
            "variant_id",
            "universe_manifest",
            "universe_dataset_id",
            "universe_membership_hash",
            "universe_listing_ids",
            "cohort_window",
            "driven_window",
            "warmup_days",
            "input_fingerprints",
            "research_plan_sha256",
            "identity_completeness",
            "source_product",
            "exit_policy",
            "strategy_repo_commit_hash",
            "plugin_artifact_sha256",
            "contract_version",
            "published_window_start_date",
            "boundary",
            "events",
            "event_records",
            "ledger_sha256",
            "event_evidence_sha256",
            "canonical_evidence_sha256",
        )
        for key in required:
            if key not in evidence:
                raise PreflightError(f"CPO event evidence is missing required field {key!r}")
        if evidence["strategy_run_id"] != strategy_run_id:
            raise PreflightError(
                "CPO event evidence strategy_run_id does not match StrategyRun"
            )
        if evidence["plugin_id"] != plugin_id or evidence["plugin_version"] != plugin_version:
            raise PreflightError(
                "CPO event evidence plugin identity does not match StrategyRun"
            )
        arm = evidence["arm"]
        if arm not in _STAGE_ARMS:
            raise PreflightError(f"unsupported CPO stage arm {arm!r}")
        params = evidence["params"]
        if not isinstance(params, dict):
            raise PreflightError("CPO event evidence params must be an object")
        if params.get("arm") != arm:
            raise PreflightError("CPO event evidence params.arm does not match arm")
        if not _is_sha256(evidence["params_sha256"]):
            raise PreflightError("CPO event evidence params_sha256 must be a SHA-256")
        if _canonical_sha256(params) != evidence["params_sha256"]:
            raise PreflightError("CPO event evidence params_sha256 does not match params")
        if run_params != params:
            raise PreflightError("CPO event evidence params do not match StrategyRun params")
        summary_params_sha = summary.get("params_sha256")
        if summary_params_sha is not None and summary_params_sha != evidence["params_sha256"]:
            raise PreflightError(
                "CPO event evidence params_sha256 does not match StrategyRun result_summary"
            )
        if summary_params_sha is None:
            raise PreflightError("StrategyRun result_summary is missing params_sha256")

        evidence_experiment = evidence["experiment_id"]
        evidence_variant = evidence["variant_id"]
        if evidence_experiment is None and evidence_variant is None:
            pass
        elif not (
            isinstance(evidence_experiment, str)
            and isinstance(evidence_variant, str)
            and evidence_experiment
            and evidence_variant
        ):
            raise PreflightError("CPO event evidence experiment/variant identity is incomplete")
        if (evidence_experiment, evidence_variant) != (run_experiment_id, run_variant_id):
            raise PreflightError(
                "CPO event evidence experiment/variant does not match StrategyRun"
            )

        research_plan_sha = evidence["research_plan_sha256"]
        if not _is_sha256(research_plan_sha):
            raise PreflightError(
                "CPO event evidence research_plan_sha256 must be a lowercase SHA-256"
            )
        summary_plan_sha = summary.get("research_plan_sha256")
        if summary_plan_sha != research_plan_sha:
            raise PreflightError(
                "CPO event evidence research_plan_sha256 does not match result_summary"
            )
        research_plan = summary.get("research_plan")
        if isinstance(research_plan, dict):
            if _canonical_sha256(research_plan) != research_plan_sha:
                raise PreflightError(
                    "StrategyRun result_summary research_plan does not match its digest"
                )
            date_scope = research_plan.get("date_scope")
            if isinstance(date_scope, dict):
                cohort = _require_mapping(evidence, "cohort_window", context)
                if date_scope.get("signal_start") != cohort.get("start_date"):
                    raise PreflightError(
                        "CPO cohort start does not match frozen research_plan date_scope"
                    )
                if date_scope.get("signal_end") != cohort.get("end_date"):
                    raise PreflightError(
                        "CPO cohort end does not match frozen research_plan date_scope"
                    )
                if date_scope.get("warmup_days") != evidence["warmup_days"]:
                    raise PreflightError(
                        "CPO warmup_days does not match frozen research_plan date_scope"
                    )
        else:
            raise PreflightError("StrategyRun result_summary has no frozen research_plan")
        completeness = evidence["identity_completeness"]
        if completeness != "COMPLETE":
            raise PreflightError(
                f"CPO StrategyRun identity_completeness is {completeness!r}, expected 'COMPLETE'"
            )
        if summary.get("identity_completeness") not in (None, completeness):
            raise PreflightError(
                "CPO event evidence identity_completeness does not match result_summary"
            )
        if summary.get("identity_completeness") is None:
            raise PreflightError(
                "StrategyRun result_summary is missing identity_completeness"
            )
        if not isinstance(evidence["source_product"], str) or not evidence["source_product"]:
            raise PreflightError("CPO event evidence source_product is missing")
        if not isinstance(evidence["exit_policy"], str) or not evidence["exit_policy"]:
            raise PreflightError("CPO event evidence exit_policy is missing")
        if not isinstance(evidence["strategy_repo_commit_hash"], str) or not (
            7 <= len(evidence["strategy_repo_commit_hash"]) <= 40
        ):
            raise PreflightError("CPO event evidence strategy_repo_commit_hash is invalid")
        if evidence["strategy_repo_commit_hash"] != run_commit:
            raise PreflightError(
                "CPO event evidence strategy_repo_commit_hash does not match StrategyRun"
            )
        if not _is_sha256(evidence["plugin_artifact_sha256"]):
            raise PreflightError(
                "CPO event evidence plugin_artifact_sha256 must be a SHA-256"
            )
        if evidence["plugin_artifact_sha256"] != run_artifact:
            raise PreflightError(
                "CPO event evidence plugin_artifact_sha256 does not match StrategyRun"
            )
        if not isinstance(evidence["contract_version"], str) or not evidence["contract_version"]:
            raise PreflightError("CPO event evidence contract_version is missing")
        if evidence["contract_version"] != run_contract:
            raise PreflightError(
                "CPO event evidence contract_version does not match StrategyRun"
            )

        if _canonical_sha256(run_universe) != _canonical_sha256(evidence["universe_manifest"]):
            raise PreflightError(
                "CPO event evidence universe_manifest does not match StrategyRun universe"
            )
        manifest = _require_mapping(evidence, "universe_manifest", context)
        membership_hash = evidence["universe_membership_hash"]
        if not _is_sha256(membership_hash):
            raise PreflightError(
                "CPO event evidence universe_membership_hash must be a SHA-256"
            )
        dataset_id = evidence["universe_dataset_id"]
        raw_listing_ids = evidence["universe_listing_ids"]
        if not isinstance(raw_listing_ids, list) or not raw_listing_ids or any(
            not isinstance(item, str) or not item for item in raw_listing_ids
        ):
            raise PreflightError(
                "CPO event evidence universe_listing_ids must be a non-empty list of ids"
            )
        listing_ids = tuple(sorted(set(raw_listing_ids)))
        if list(listing_ids) != raw_listing_ids:
            raise PreflightError(
                "CPO event evidence universe_listing_ids must be sorted and unique"
            )
        manifest_listing_ids = manifest.get("listing_ids")
        if manifest_listing_ids is not None and tuple(sorted(manifest_listing_ids)) != listing_ids:
            raise PreflightError(
                "CPO event evidence universe_listing_ids do not match universe_manifest"
            )
        intervals: tuple[tuple[str, str, str | None], ...] = ()
        universe_start: date | None = None
        universe_end: date | None = None
        universe_tag: str | None = (
            manifest.get("tag") if isinstance(manifest.get("tag"), str) else None
        )
        if dataset_id is None:
            if manifest.get("source") != "legacy_static":
                raise PreflightError(
                    "CPO event evidence without universe_dataset_id must be legacy_static"
                )
            if manifest.get("content_hash") != membership_hash:
                raise PreflightError(
                    "CPO static universe manifest content_hash does not match membership hash"
                )
            expected = Universe.of(listing_ids).content_hash()
            if expected != membership_hash:
                raise PreflightError(
                    "CPO static universe membership hash does not match listing ids"
                )
            if run_universe_dataset_id is not None:
                raise PreflightError(
                    "StrategyRun universe_dataset_id is set but evidence has none"
                )
        else:
            if not isinstance(dataset_id, str):
                raise PreflightError("CPO universe_dataset_id must be a string UUID")
            try:
                uuid.UUID(dataset_id)
            except ValueError as exc:
                raise PreflightError(
                    f"CPO universe_dataset_id is not a UUID: {dataset_id!r}"
                ) from exc
            if manifest.get("source") != "universe_dataset":
                raise PreflightError(
                    "CPO dataset-bound evidence universe_manifest.source must be universe_dataset"
                )
            if manifest.get("universe_dataset_id") != dataset_id:
                raise PreflightError(
                    "CPO universe_manifest.universe_dataset_id does not match evidence"
                )
            if manifest.get("membership_content_hash") != membership_hash:
                raise PreflightError(
                    "CPO universe_manifest.membership_content_hash does not match evidence"
                )
            if run_universe_dataset_id is None or str(run_universe_dataset_id) != dataset_id:
                raise PreflightError(
                    "CPO event evidence universe_dataset_id does not match StrategyRun"
                )
            header = queries.read_universe_dataset_header_row(self.db_url, dataset_id)
            if header is None:
                raise PreflightError(
                    f"frozen UniverseDataset {dataset_id!r} is not published"
                )
            (
                header_definition_id,
                header_definition_version,
                header_definition_sha,
                header_start,
                header_end,
                header_temporal,
                header_membership_hash,
                header_interval_count,
                header_listing_count,
                header_builder_version,
                header_exclusion,
                header_source_fingerprints,
                header_commit,
            ) = header[:13]
            if header_temporal != "valid_time":
                raise PreflightError(
                    f"unsupported UniverseDataset temporal_semantics {header_temporal!r}"
                )
            if header_membership_hash != membership_hash:
                raise PreflightError(
                    "UniverseDataset header membership_content_hash does not match evidence"
                )
            for manifest_key, header_value in (
                ("definition_id", header_definition_id),
                ("definition_version", header_definition_version),
                ("definition_sha256", header_definition_sha),
                ("temporal_semantics", header_temporal),
                ("strategy_repo_commit_hash", header_commit),
                ("builder_semantics_version", header_builder_version),
            ):
                if manifest_key in manifest and manifest[manifest_key] != header_value:
                    raise PreflightError(
                        f"UniverseDataset {manifest_key} does not match frozen universe_manifest"
                    )
            if manifest.get("source_fingerprints") is not None and list(
                manifest["source_fingerprints"]
            ) != list(header_source_fingerprints or []):
                raise PreflightError(
                    "UniverseDataset source_fingerprints do not match frozen universe_manifest"
                )
            if manifest.get("date_range") is not None:
                expected_range = [
                    header_start.isoformat()
                    if isinstance(header_start, date)
                    else str(header_start),
                    header_end.isoformat()
                    if isinstance(header_end, date)
                    else str(header_end),
                ]
                if list(manifest["date_range"]) != expected_range:
                    raise PreflightError(
                        "UniverseDataset date_range does not match frozen universe_manifest"
                    )
            universe_start = (
                header_start
                if isinstance(header_start, date)
                else date.fromisoformat(str(header_start))
            )
            universe_end = (
                header_end
                if isinstance(header_end, date)
                else date.fromisoformat(str(header_end))
            )
            rows = queries.read_universe_membership_rows(self.db_url, dataset_id)
            if len(rows) != int(header_interval_count):
                raise PreflightError(
                    "UniverseDataset membership interval count mismatch: "
                    f"header={header_interval_count} actual={len(rows)}"
                )
            parsed_rows: list[list[object]] = []
            distinct: set[str] = set()
            for row_item in rows:
                item_listing = str(row_item[0])
                vf = (
                    row_item[1]
                    if isinstance(row_item[1], date)
                    else date.fromisoformat(str(row_item[1]))
                )
                vt_raw = row_item[2]
                vt = None if vt_raw is None else (
                    vt_raw if isinstance(vt_raw, date) else date.fromisoformat(str(vt_raw))
                )
                if vt is not None and not vf < vt:
                    raise PreflightError(
                        f"UniverseDataset membership interval is empty for {item_listing}"
                    )
                vf_iso = vf.isoformat()
                vt_iso = None if vt is None else vt.isoformat()
                parsed_rows.append([item_listing, vf_iso, vt_iso])
                distinct.add(item_listing)
                intervals += ((item_listing, vf_iso, vt_iso),)
            if len(distinct) != int(header_listing_count):
                raise PreflightError(
                    "UniverseDataset distinct listing count mismatch: "
                    f"header={header_listing_count} actual={len(distinct)}"
                )
            if tuple(sorted(distinct)) != listing_ids:
                raise PreflightError(
                    "UniverseDataset membership listings do not match universe_listing_ids"
                )
            recomputed_membership = _canonical_sha256(parsed_rows)
            if recomputed_membership != header_membership_hash:
                raise PreflightError(
                    "UniverseDataset membership content hash mismatch: "
                    f"header={header_membership_hash[:12]} recomputed={recomputed_membership[:12]}"
                )

        cohort = _require_mapping(evidence, "cohort_window", context)
        cohort_start = _parse_date(cohort.get("start_date"), "cohort_window.start_date")
        cohort_end = _parse_date(cohort.get("end_date"), "cohort_window.end_date")
        if cohort_start > cohort_end:
            raise PreflightError("CPO cohort_window start is after end")
        driven = _require_mapping(evidence, "driven_window", context)
        driven_start = _parse_date(driven.get("start_date"), "driven_window.start_date")
        driven_end = _parse_date(driven.get("end_date"), "driven_window.end_date")
        if driven_start > driven_end:
            raise PreflightError("CPO driven_window start is after end")
        if driven_end != cohort_end:
            raise PreflightError("CPO driven_window end does not match cohort_window end")
        if driven_start > cohort_start:
            raise PreflightError("CPO driven_window does not cover cohort start")
        warmup_days = evidence["warmup_days"]
        if isinstance(warmup_days, bool) or not isinstance(warmup_days, int) or warmup_days < 0:
            raise PreflightError("CPO event evidence warmup_days must be a non-negative integer")
        published_start = _parse_date(
            evidence["published_window_start_date"], "published_window_start_date"
        )
        if not cohort_start <= published_start <= cohort_end:
            raise PreflightError(
                "CPO published_window_start_date lies outside the cohort window"
            )
        if dataset_id is not None:
            assert universe_start is not None and universe_end is not None
            if not (universe_start <= driven_start and driven_end <= universe_end):
                raise PreflightError(
                    "frozen UniverseDataset coverage does not contain the driven window"
                )

        _validate_input_fingerprints(
            evidence, fingerprints, require_feature_product=True
        )

        digest = evidence["event_evidence_sha256"]
        canonical_digest = evidence["canonical_evidence_sha256"]
        if not _is_sha256(digest) or digest != canonical_digest:
            raise PreflightError("CPO event evidence digest fields are missing or inconsistent")
        recomputed_digest = _canonical_sha256(
            {key: value for key, value in evidence.items() if key not in _DIGEST_FIELDS}
        )
        if recomputed_digest != digest:
            raise PreflightError(
                "CPO event evidence digest mismatch: "
                f"stored={digest[:12]} recomputed={recomputed_digest[:12]}"
            )
        if evidence["ledger_sha256"] != _canonical_sha256(evidence["event_records"]):
            raise PreflightError("CPO event ledger_sha256 does not match event_records")
        self._validate_stage_ledger(evidence, arm=arm)

        return StrategyRunEventEvidence(
            strategy_run_id=strategy_run_id,
            plugin_id=plugin_id,
            plugin_version=plugin_version,
            event_evidence=evidence,
            input_fingerprints=fingerprints,
            params=params,
            universe_manifest=manifest,
            universe_dataset_id=None if dataset_id is None else str(dataset_id),
            universe_membership_hash=membership_hash,
            universe_listing_ids=listing_ids,
            universe_intervals=intervals,
            universe_start_date=universe_start,
            universe_end_date=universe_end,
            universe_tag=universe_tag,
            experiment_id=evidence_experiment,
            variant_id=evidence_variant,
            strategy_repo_commit_hash=evidence["strategy_repo_commit_hash"],
            plugin_artifact_sha256=evidence["plugin_artifact_sha256"],
            contract_version=evidence["contract_version"],
        )

    def _validate_stage_ledger(
        self, evidence: dict[str, object], *, arm: str
    ) -> None:
        records = evidence.get("event_records")
        chains = evidence.get("events")
        if not isinstance(records, list) or not isinstance(chains, list):
            raise PreflightError("CPO stage evidence events/event_records must be lists")
        if any(not isinstance(item, dict) for item in records):
            raise PreflightError("CPO event_records contains a non-object")
        if any(not isinstance(item, dict) for item in chains):
            raise PreflightError("CPO events contains a non-object")

        published_start = _parse_date(
            evidence["published_window_start_date"], "published_window_start_date"
        )
        driven = _require_mapping(evidence, "driven_window", "event_evidence")
        driven_start = _parse_date(driven.get("start_date"), "driven_window.start_date")
        driven_end = _parse_date(driven.get("end_date"), "driven_window.end_date")
        last_decision_day = _parse_date(
            evidence.get("last_decision_day"), "last_decision_day"
        )
        if not driven_start <= last_decision_day <= driven_end:
            raise PreflightError(
                "CPO last_decision_day lies outside the frozen driven window"
            )
        if published_start > last_decision_day:
            raise PreflightError(
                "CPO published_window_start_date is after last_decision_day"
            )
        if not driven_start <= published_start <= driven_end:
            raise PreflightError(
                "CPO published_window_start_date lies outside the frozen driven window"
            )
        input_fingerprints_sha = _canonical_sha256(evidence["input_fingerprints"])
        expected_origin = "ACTIVITY_ONSET" if arm == "AP" else "Z_CANDIDATE"
        expected_signal_stage = {
            "Z": "Z_CANDIDATE",
            "ZA": "ACTIVITY_ONSET",
            "ZP": "PRICE_CONFIRMATION",
            "ZAP": "PRICE_CONFIRMATION",
            "AP": "PRICE_CONFIRMATION",
        }[arm]
        expected_signal_terminal = {
            "Z": "Z_ENTRY",
            "ZA": "ACTIVITY_ONSET",
            "ZP": "PRICE_CONFIRMED",
            "ZAP": "PRICE_CONFIRMED",
            "AP": "PRICE_CONFIRMED",
        }[arm]
        allowed_terminals = {
            "Z": {"Z_ENTRY"},
            "ZA": {"ACTIVITY_ONSET", "ACTIVITY_TIMEOUT", "DATA_BLOCKED"},
            "ZP": {
                "PRICE_CONFIRMED",
                "PRICE_TIMEOUT",
                "OPPOSING_PRICE_EVENT",
                "DATA_BLOCKED",
            },
            "ZAP": {
                "ACTIVITY_TIMEOUT",
                "PRICE_CONFIRMED",
                "PRICE_TIMEOUT",
                "OPPOSING_PRICE_EVENT",
                "DATA_BLOCKED",
            },
            "AP": {
                "PRICE_CONFIRMED",
                "PRICE_TIMEOUT",
                "OPPOSING_PRICE_EVENT",
                "DATA_BLOCKED",
            },
        }[arm]

        chain_by_id: dict[str, dict[str, object]] = {}
        for chain in chains:
            chain_id = chain.get("chain_id")
            if not isinstance(chain_id, str) or not chain_id:
                raise PreflightError("CPO chain summary has no chain_id")
            if chain_id in chain_by_id:
                raise PreflightError(f"duplicate CPO chain summary {chain_id!r}")
            if chain.get("event_id") is not None and chain.get("event_id") != chain_id:
                raise PreflightError(f"CPO chain {chain_id!r} event_id disagrees with chain_id")
            if chain.get("listing_id") is None or chain.get("event_date") is None:
                raise PreflightError(f"CPO chain {chain_id!r} is missing required stage dates")
            if chain.get("strategy_family") != _STAGE_PLUGIN:
                raise PreflightError(f"CPO chain {chain_id!r} strategy_family mismatch")
            if chain.get("strategy_run_id") != evidence["strategy_run_id"]:
                raise PreflightError(f"CPO chain {chain_id!r} run identity mismatch")
            if chain.get("plugin_id") != evidence["plugin_id"]:
                raise PreflightError(f"CPO chain {chain_id!r} plugin identity mismatch")
            if chain.get("plugin_version") != evidence["plugin_version"]:
                raise PreflightError(f"CPO chain {chain_id!r} plugin version mismatch")
            if chain.get("arm") != arm:
                raise PreflightError(f"CPO chain {chain_id!r} arm mismatch")
            if chain.get("params_sha256") != evidence["params_sha256"]:
                raise PreflightError(f"CPO chain {chain_id!r} params digest mismatch")
            if chain.get("universe_dataset_id") != evidence["universe_dataset_id"]:
                raise PreflightError(f"CPO chain {chain_id!r} universe dataset mismatch")
            if chain.get("universe_membership_hash") != evidence["universe_membership_hash"]:
                raise PreflightError(f"CPO chain {chain_id!r} universe membership mismatch")
            chain_by_id[chain_id] = chain

        ledger_records: list[dict[str, object]] = []
        ledger_indexes: dict[int, str] = {}
        boundary_records: list[dict[str, object]] = []
        open_records: list[dict[str, object]] = []
        records_by_chain: dict[str, list[dict[str, object]]] = {}
        seen_event_ids: set[str] = set()

        def _check_record_identity(record: dict[str, object], label: str) -> None:
            if record.get("strategy_run_id") != evidence["strategy_run_id"]:
                raise PreflightError(f"{label} strategy_run_id mismatch")
            if record.get("plugin_id") != evidence["plugin_id"]:
                raise PreflightError(f"{label} plugin_id mismatch")
            if record.get("plugin_version") != evidence["plugin_version"]:
                raise PreflightError(f"{label} plugin_version mismatch")
            if record.get("arm") != arm:
                raise PreflightError(f"{label} arm mismatch")
            if record.get("params_sha256") != evidence["params_sha256"]:
                raise PreflightError(f"{label} params digest mismatch")
            if record.get("experiment_id") != evidence["experiment_id"]:
                raise PreflightError(f"{label} experiment_id mismatch")
            if record.get("variant_id") != evidence["variant_id"]:
                raise PreflightError(f"{label} variant_id mismatch")
            if record.get("universe_dataset_id") != evidence["universe_dataset_id"]:
                raise PreflightError(f"{label} universe dataset mismatch")
            if record.get("universe_membership_hash") != evidence["universe_membership_hash"]:
                raise PreflightError(f"{label} universe membership mismatch")
            if record.get("input_fingerprints_sha256") != input_fingerprints_sha:
                raise PreflightError(f"{label} input fingerprint digest mismatch")

        for record in records:
            event_id = record.get("event_id")
            if not isinstance(event_id, str) or not event_id:
                raise PreflightError("CPO event record has no event_id")
            if event_id in seen_event_ids:
                raise PreflightError(f"duplicate CPO event identity {event_id!r}")
            seen_event_ids.add(event_id)
            category = record.get("category")
            if category not in _RECORD_CATEGORIES:
                raise PreflightError(f"CPO event record has unsupported category {category!r}")
            if not isinstance(record.get("listing_id"), str) or not record.get("listing_id"):
                raise PreflightError(f"CPO event record {event_id!r} lacks listing_id")
            event_day = _parse_date(record.get("event_date"), f"event {event_id} date")
            if not driven_start <= event_day <= last_decision_day:
                raise PreflightError(
                    f"CPO event record {event_id!r} date lies outside the driven window"
                )
            expected_window = "warmup" if event_day < published_start else "published"
            if record.get("window") != expected_window:
                raise PreflightError(
                    f"CPO event record {event_id!r} window {record.get('window')!r} "
                    "disagrees with date boundary"
                )
            _check_record_identity(record, f"CPO event record {event_id!r}")
            chain_id = record.get("chain_id")

            if category == "boundary":
                if record.get("listing_id") != "__RUN__" or chain_id is not None:
                    raise PreflightError("CPO boundary record must be a run-level observation")
                if record.get("event_type") != "PUBLISHED_WINDOW_BOUNDARY":
                    raise PreflightError("CPO boundary record has unexpected event_type")
                if event_day != published_start:
                    raise PreflightError("CPO boundary record date does not match published start")
                if record.get("reason") != "WARMUP_TO_PUBLISHED":
                    raise PreflightError("CPO boundary record has unexpected reason")
                boundary_records.append(record)

            if category == "open_chain":
                if "ledger_index" in record and record.get("ledger_index") is not None:
                    raise PreflightError("CPO open-chain record cannot carry ledger_index")
                if not isinstance(chain_id, str) or chain_id not in chain_by_id:
                    raise PreflightError(
                        f"CPO open-chain record {event_id!r} references unknown chain {chain_id!r}"
                    )
                if record.get("event_type") != "OPEN_CHAIN_AT_RUN_END":
                    raise PreflightError("CPO open-chain record has unexpected event_type")
                if record.get("terminal_status") != "PENDING_AT_RUN_END":
                    raise PreflightError("CPO open-chain record must preserve PENDING_AT_RUN_END")
                if record.get("reason") != "RUN_END_OBSERVATION":
                    raise PreflightError("CPO open-chain record has unexpected reason")
                if event_day != last_decision_day:
                    raise PreflightError("CPO open-chain record date must equal last_decision_day")
                if record.get("observed_through_date") != last_decision_day.isoformat():
                    raise PreflightError("CPO open-chain record observed_through_date mismatch")
                if not isinstance(record.get("stage"), str) or not record.get("stage"):
                    raise PreflightError("CPO open-chain record has no stage")
                open_records.append(record)
                records_by_chain.setdefault(chain_id, []).append(record)
                continue

            ledger_index = record.get("ledger_index")
            if (
                isinstance(ledger_index, bool)
                or not isinstance(ledger_index, int)
                or ledger_index < 0
            ):
                raise PreflightError(
                    f"CPO event record {event_id!r} has invalid ledger_index"
                )
            if ledger_index in ledger_indexes:
                raise PreflightError(
                    f"CPO event ledger_index {ledger_index} is duplicated by "
                    f"{event_id!r} and {ledger_indexes[ledger_index]!r}"
                )
            ledger_indexes[ledger_index] = event_id
            ledger_records.append(record)

            if category == "boundary":
                continue

            if category in ("diagnostic", "suppressed"):
                if category == "diagnostic":
                    if record.get("event_type") not in _DIAGNOSTIC_EVENT_TYPES:
                        raise PreflightError(
                            f"CPO diagnostic record {event_id!r} has unsupported event_type"
                        )
                else:
                    if record.get("event_type") not in _SUPPRESSED_EVENT_TYPES:
                        raise PreflightError(
                            f"CPO suppressed record {event_id!r} has unsupported event_type"
                        )
                    if chain_id is not None:
                        raise PreflightError(
                            "CPO suppressed record must not claim a parent chain"
                        )
                    if record.get("reason") not in ("OPEN_CHAIN", "REFRACTORY"):
                        raise PreflightError("CPO suppressed record has unsupported reason")
                details = record.get("details")
                if not isinstance(details, dict):
                    raise PreflightError(
                        f"CPO {category} record {event_id!r} details must be object"
                    )
                if "reason" not in record or not (
                    record.get("reason") is None or isinstance(record.get("reason"), str)
                ):
                    raise PreflightError(f"CPO {category} record {event_id!r} has invalid reason")
                if chain_id is not None:
                    if not isinstance(chain_id, str) or chain_id not in chain_by_id:
                        raise PreflightError(
                            f"CPO {category} record {event_id!r} references unknown chain "
                            f"{chain_id!r}"
                        )
                    records_by_chain.setdefault(chain_id, []).append(record)
                continue

            if category not in ("stage", "terminal"):
                raise PreflightError(f"CPO event record has unsupported category {category!r}")
            if not isinstance(chain_id, str) or chain_id not in chain_by_id:
                raise PreflightError(
                    f"CPO event record {event_id!r} references unknown parent chain {chain_id!r}"
                )
            records_by_chain.setdefault(chain_id, []).append(record)

        if set(ledger_indexes) != set(range(len(ledger_records))):
            raise PreflightError(
                "CPO event ledger_indices must be unique and contiguous from zero"
            )
        ledger_records.sort(key=lambda item: int(item["ledger_index"]))
        if len(boundary_records) != 1:
            raise PreflightError(
                "CPO stage evidence must contain exactly one published boundary record, "
                f"got {len(boundary_records)}"
            )
        boundary = boundary_records[0]
        details = boundary.get("details")
        if not isinstance(details, dict):
            raise PreflightError("CPO boundary record details must be an object")
        if details.get("published_start_date") != published_start.isoformat():
            raise PreflightError("CPO boundary details published_start_date mismatch")
        raw_warmup_end = details.get("warmup_end_date")
        if raw_warmup_end is not None:
            warmup_end = _parse_date(raw_warmup_end, "warmup_end_date")
            if warmup_end >= published_start:
                raise PreflightError("CPO boundary warmup_end_date must precede published start")
            if warmup_end < driven_start:
                raise PreflightError("CPO boundary warmup_end_date lies before driven window")
        else:
            warmup_end = None
        if evidence["warmup_days"] > 0 and warmup_end is None:
            raise PreflightError(
                "CPO boundary with warmup_days > 0 requires a warmup_end_date"
            )
        boundary_open_chains = details.get("open_chains")
        if not isinstance(boundary_open_chains, list):
            raise PreflightError("CPO boundary details.open_chains must be a list")
        if details.get("open_chain_count") != len(boundary_open_chains):
            raise PreflightError("CPO boundary open_chain_count mismatch")
        boundary_open_ids: set[str] = set()
        boundary_open_listings: set[str] = set()
        for open_item in boundary_open_chains:
            if not isinstance(open_item, dict):
                raise PreflightError("CPO boundary open_chains contains a non-object")
            open_chain_id = open_item.get("chain_id")
            if not isinstance(open_chain_id, str) or open_chain_id not in chain_by_id:
                raise PreflightError(
                    f"CPO boundary references unknown open chain {open_chain_id!r}"
                )
            if open_chain_id in boundary_open_ids:
                raise PreflightError(
                    f"CPO boundary references open chain {open_chain_id!r} more than once"
                )
            boundary_open_ids.add(open_chain_id)
            chain = chain_by_id[open_chain_id]
            open_listing = open_item.get("listing_id")
            if not isinstance(open_listing, str) or open_listing != chain.get("listing_id"):
                raise PreflightError("CPO boundary open-chain listing mismatch")
            if open_listing in boundary_open_listings:
                raise PreflightError("CPO boundary has duplicate open-chain listings")
            boundary_open_listings.add(open_listing)
            origin_event_type = open_item.get("origin_event_type")
            if origin_event_type != expected_origin:
                raise PreflightError("CPO boundary open-chain origin event type mismatch")
            if open_item.get("origin_date") != chain.get("event_date"):
                raise PreflightError("CPO boundary open-chain origin date mismatch")
            if chain.get("chain_origin") != origin_event_type:
                raise PreflightError("CPO boundary open-chain summary origin mismatch")
            if open_item.get("z_date") != chain.get("z_date"):
                raise PreflightError("CPO boundary open-chain z_date mismatch")
            if open_item.get("activity_date") is not None:
                if open_item.get("activity_date") != chain.get("activity_date"):
                    raise PreflightError("CPO boundary open-chain activity_date mismatch")
                _parse_date(open_item.get("activity_date"), "boundary activity_date")
            if open_item.get("z_date") is not None:
                _parse_date(open_item.get("z_date"), "boundary z_date")
            if not isinstance(open_item.get("opposing_price"), bool):
                raise PreflightError("CPO boundary open-chain opposing_price must be boolean")
            expected_stage = (
                "await_price"
                if origin_event_type == "ACTIVITY_ONSET"
                else (
                    "await_price"
                    if open_item.get("activity_date") is not None
                    else ("await_price_from_z" if arm == "ZP" else "await_activity")
                )
            )
            if open_item.get("stage") != expected_stage:
                raise PreflightError("CPO boundary open-chain stage mismatch")

        expected_boundary = {
            "begun": True,
            "published_start_date": published_start.isoformat(),
            "warmup_end_date": raw_warmup_end,
            "open_chain_count": len(boundary_open_chains),
            "open_chains": boundary_open_chains,
        }
        if evidence.get("boundary") != expected_boundary:
            raise PreflightError(
                "CPO event evidence boundary does not match the boundary record"
            )

        for chain_id, chain in chain_by_id.items():
            chain_records = records_by_chain.get(chain_id, [])
            if not chain_records:
                raise PreflightError(f"CPO chain {chain_id!r} has no event records")
            stages = sorted(
                (item for item in chain_records if item.get("category") == "stage"),
                key=lambda item: int(item.get("ledger_index", -1)),
            )
            terminals = sorted(
                (item for item in chain_records if item.get("category") == "terminal"),
                key=lambda item: int(item.get("ledger_index", -1)),
            )
            diagnostics = sorted(
                (item for item in chain_records if item.get("category") == "diagnostic"),
                key=lambda item: int(item.get("ledger_index", -1)),
            )
            chain_open_records = [
                item for item in chain_records if item.get("category") == "open_chain"
            ]
            if not stages:
                raise PreflightError(f"CPO chain {chain_id!r} has no stage record")
            by_stage: dict[str, dict[str, object]] = {}
            prior_date: date | None = None
            for stage_record in stages:
                stage = stage_record.get("event_type")
                if stage not in _STAGE_NAMES:
                    raise PreflightError(f"CPO chain {chain_id!r} has unknown stage {stage!r}")
                if stage_record.get("stage") != stage:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage field disagrees with event_type"
                    )
                if stage in by_stage:
                    raise PreflightError(f"CPO chain {chain_id!r} repeats stage {stage}")
                by_stage[str(stage)] = stage_record
                if stage_record.get("listing_id") != chain.get("listing_id"):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage listing disagrees with summary"
                    )
                if stage_record.get("chain_origin") != expected_origin:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage chain_origin is wrong for arm {arm}"
                    )
                if not isinstance(stage_record.get("chain_origin_date"), str):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage chain_origin_date is missing"
                    )
                _parse_date(stage_record.get("chain_origin_date"), "chain_origin_date")
                if not isinstance(stage_record.get("is_chain_origin"), bool):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage is_chain_origin must be boolean"
                    )
                if not isinstance(stage_record.get("signal_emitted"), bool):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage signal_emitted must be a boolean"
                    )
                stage_day = _parse_date(
                    stage_record.get("event_date"), f"CPO chain {chain_id} {stage} date"
                )
                if prior_date is not None and stage_day <= prior_date:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stages are not strictly chronological"
                    )
                prior_date = stage_day
                if stage == expected_signal_stage:
                    if stage_record.get("signal_emitted") is not True:
                        raise PreflightError(
                            f"CPO arm {arm} signal stage {stage} must emit the unique signal"
                        )
                    if stage_record.get("signal_stage") != expected_signal_stage:
                        raise PreflightError("CPO signal_stage disagrees with arm mapping")
                    if stage_record.get("signal_date") != stage_record.get("event_date"):
                        raise PreflightError("CPO signal_date disagrees with signal stage date")
                else:
                    if stage_record.get("signal_emitted") is not False:
                        raise PreflightError(
                            f"CPO stage {stage} must not carry a duplicated parent signal"
                        )
                    if (
                        stage_record.get("signal_stage") is not None
                        or stage_record.get("signal_date") is not None
                    ):
                        raise PreflightError(
                            "CPO non-signal stage carries signal stage/date metadata"
                        )
                z_raw = stage_record.get("z_date")
                z_candidate_raw = stage_record.get("z_candidate_date")
                if z_raw != z_candidate_raw:
                    raise PreflightError("CPO stage z_date/z_candidate_date mismatch")
                if z_raw is not None:
                    _parse_date(z_raw, "stage z_date")
                activity_raw = stage_record.get("activity_date")
                activity_onset_raw = stage_record.get("activity_onset_date")
                if activity_raw != activity_onset_raw:
                    raise PreflightError("CPO stage activity_date/activity_onset_date mismatch")
                if activity_raw is not None:
                    _parse_date(activity_raw, "stage activity_date")
                price_raw = stage_record.get("price_confirmation_date")
                if price_raw is not None:
                    _parse_date(price_raw, "stage price_confirmation_date")
                if stage == "Z_CANDIDATE":
                    if z_raw != stage_record.get("event_date"):
                        raise PreflightError("CPO Z_CANDIDATE stage z_date disagrees with date")
                    if activity_raw is not None or price_raw is not None:
                        raise PreflightError(
                            "CPO Z_CANDIDATE stage has later-stage dates populated"
                        )
                elif stage == "ACTIVITY_ONSET":
                    if activity_raw != stage_record.get("event_date"):
                        raise PreflightError(
                            "CPO ACTIVITY_ONSET stage date disagrees with activity_date"
                        )
                    if price_raw is not None:
                        raise PreflightError(
                            "CPO ACTIVITY_ONSET stage has a price_confirmation_date"
                        )
                    if arm == "AP":
                        if z_raw is not None:
                            raise PreflightError("CPO AP activity stage must not have a z_date")
                        if stage_record.get("activity_lag") is not None:
                            raise PreflightError("CPO AP activity origin must not have a lag")
                    elif z_raw is None:
                        raise PreflightError(
                            "CPO activity stage requires the originating z_date"
                        )
                else:  # PRICE_CONFIRMATION
                    if price_raw != stage_record.get("event_date"):
                        raise PreflightError(
                            "CPO PRICE_CONFIRMATION stage date disagrees with price date"
                        )
                    if "ACTIVITY_ONSET" in by_stage:
                        if activity_raw != by_stage["ACTIVITY_ONSET"].get("event_date"):
                            raise PreflightError(
                                "CPO price stage activity_date disagrees with activity stage"
                            )
                    elif arm == "ZP":
                        if activity_raw is not None:
                            raise PreflightError(
                                "CPO ZP price stage must not fabricate an activity_date"
                            )
                    else:
                        raise PreflightError(
                            "CPO price confirmation requires a prior Activity onset"
                        )
                    if z_raw != (by_stage.get("Z_CANDIDATE", {}).get("event_date")):
                        if arm != "AP" or z_raw is not None:
                            raise PreflightError(
                                "CPO price stage z_date disagrees with the Z stage"
                            )
                for lag_key, max_lag in (("activity_lag", 20), ("price_lag", 20)):
                    lag = stage_record.get(lag_key)
                    if lag is not None:
                        if isinstance(lag, bool) or not isinstance(lag, int):
                            raise PreflightError(f"CPO {lag_key} must be an integer")
                        if not 1 <= lag <= max_lag:
                            raise PreflightError(
                                f"CPO {lag_key} {lag} is outside [1,{max_lag}]"
                            )
                for value_key in ("z_value", "activity_value", "price_value"):
                    value = stage_record.get(value_key)
                    if value is not None and (
                        isinstance(value, bool) or not isinstance(value, (int, float))
                    ):
                        raise PreflightError(f"CPO {value_key} must be numeric or null")
                if not isinstance(stage_record.get("opposing_price"), bool):
                    raise PreflightError("CPO stage opposing_price must be boolean")

            origin_records = [
                item for item in stages if bool(item.get("is_chain_origin", False))
            ]
            if len(origin_records) != 1:
                raise PreflightError(
                    f"CPO chain {chain_id!r} must have exactly one origin stage"
                )
            origin_record = origin_records[0]
            if origin_record.get("event_type") != expected_origin:
                raise PreflightError(
                    f"CPO chain {chain_id!r} origin stage is missing or wrong for arm {arm}"
                )
            if chain.get("chain_origin") != expected_origin:
                raise PreflightError(f"CPO chain {chain_id!r} chain_origin is wrong for arm {arm}")
            if chain.get("event_date") != origin_record.get("event_date"):
                raise PreflightError(
                    f"CPO chain {chain_id!r} event_date disagrees with its origin stage"
                )
            for stage_record in stages:
                if stage_record.get("chain_origin_date") != origin_record.get("event_date"):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage chain_origin_date disagrees with origin"
                    )
                expected_origin_flag = (
                    stage_record is origin_record
                )
                if bool(stage_record.get("is_chain_origin")) != expected_origin_flag:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} stage origin flag mismatch"
                    )
            stage_set = set(by_stage)
            valid_stage_sets = {
                "Z": ({"Z_CANDIDATE"},),
                "ZA": ({"Z_CANDIDATE"}, {"Z_CANDIDATE", "ACTIVITY_ONSET"}),
                "ZP": ({"Z_CANDIDATE"}, {"Z_CANDIDATE", "PRICE_CONFIRMATION"}),
                "ZAP": (
                    {"Z_CANDIDATE"},
                    {"Z_CANDIDATE", "ACTIVITY_ONSET"},
                    {"Z_CANDIDATE", "ACTIVITY_ONSET", "PRICE_CONFIRMATION"},
                ),
                "AP": ({"ACTIVITY_ONSET"}, {"ACTIVITY_ONSET", "PRICE_CONFIRMATION"}),
            }[arm]
            if stage_set not in valid_stage_sets:
                raise PreflightError(f"CPO arm {arm} chain {chain_id!r} has invalid stages")
            if "ACTIVITY_ONSET" in by_stage and arm in ("ZA", "ZAP"):
                lag_value = by_stage["ACTIVITY_ONSET"].get("activity_lag")
                if isinstance(lag_value, bool) or not isinstance(lag_value, int):
                    raise PreflightError(
                        "CPO Activity onset stage requires an activity_lag"
                    )
            if "PRICE_CONFIRMATION" in by_stage:
                lag_value = by_stage["PRICE_CONFIRMATION"].get("price_lag")
                if isinstance(lag_value, bool) or not isinstance(lag_value, int):
                    raise PreflightError(
                        "CPO Price confirmation stage requires a price_lag"
                    )
            if chain.get("stage_event_ids") != [item.get("event_id") for item in stages]:
                raise PreflightError(f"CPO chain {chain_id!r} stage_event_ids mismatch")
            if chain.get("diagnostic_event_ids") != [
                item.get("event_id") for item in diagnostics
            ]:
                raise PreflightError(f"CPO chain {chain_id!r} diagnostic_event_ids mismatch")

            def _stage_value(record: dict[str, object], key: str) -> object:
                if key in record:
                    return record.get(key)
                return None

            z_stage = by_stage.get("Z_CANDIDATE", {})
            activity_stage = by_stage.get("ACTIVITY_ONSET", {})
            price_stage = by_stage.get("PRICE_CONFIRMATION", {})
            expected_z_date = (
                z_stage.get("z_date")
                if origin_record.get("event_type") == "Z_CANDIDATE"
                else None
            )
            if chain.get("z_date") != expected_z_date:
                raise PreflightError(f"CPO chain {chain_id!r} z_date/stage mismatch")
            if chain.get("z_candidate_date") != expected_z_date:
                raise PreflightError(f"CPO chain {chain_id!r} z_candidate_date mismatch")
            expected_activity_date = (
                activity_stage.get("activity_date") if activity_stage else None
            )
            if chain.get("activity_date") != expected_activity_date:
                raise PreflightError(f"CPO chain {chain_id!r} activity_date/stage mismatch")
            if chain.get("activity_onset_date") != expected_activity_date:
                raise PreflightError(f"CPO chain {chain_id!r} activity_onset_date mismatch")
            expected_price_date = (
                price_stage.get("price_confirmation_date") if price_stage else None
            )
            if chain.get("price_confirmation_date") != expected_price_date:
                raise PreflightError(
                    f"CPO chain {chain_id!r} price_confirmation_date/stage mismatch"
                )
            expected_z_value = (
                z_stage.get("z_value", origin_record.get("z_value")) if z_stage else None
            )
            if chain.get("z_value") != expected_z_value:
                raise PreflightError(f"CPO chain {chain_id!r} z_value mismatch")
            expected_activity_value = (
                activity_stage.get("activity_value", origin_record.get("activity_value"))
                if activity_stage
                else None
            )
            if chain.get("activity_value") != expected_activity_value:
                raise PreflightError(f"CPO chain {chain_id!r} activity_value mismatch")
            expected_price_value = price_stage.get("price_value") if price_stage else None
            if chain.get("price_value") != expected_price_value:
                raise PreflightError(f"CPO chain {chain_id!r} price_value mismatch")
            expected_activity_lag = (
                activity_stage.get("activity_lag") if activity_stage else None
            )
            if chain.get("activity_lag") != expected_activity_lag:
                raise PreflightError(f"CPO chain {chain_id!r} activity_lag mismatch")
            expected_price_lag = price_stage.get("price_lag") if price_stage else None
            if chain.get("price_lag") != expected_price_lag:
                raise PreflightError(f"CPO chain {chain_id!r} price_lag mismatch")

            terminal = terminals[0] if len(terminals) == 1 else None
            if not isinstance(chain.get("signal_emitted"), bool):
                raise PreflightError(f"CPO chain {chain_id!r} signal_emitted must be boolean")
            expected_signal = expected_signal_stage in by_stage
            if chain.get("signal_emitted") is not expected_signal:
                raise PreflightError(f"CPO chain {chain_id!r} signal_emitted mismatch")
            if expected_signal:
                signal_record = by_stage[expected_signal_stage]
                if chain.get("signal_stage") != expected_signal_stage:
                    raise PreflightError(f"CPO chain {chain_id!r} signal_stage mismatch")
                if chain.get("signal_date") != signal_record.get("signal_date"):
                    raise PreflightError(f"CPO chain {chain_id!r} signal_date mismatch")
            elif chain.get("signal_stage") is not None or chain.get("signal_date") is not None:
                raise PreflightError(
                    f"CPO chain {chain_id!r} has signal stage/date without a signal"
                )

            same_day_activity = next(
                (
                    item.get("event_date")
                    for item in diagnostics
                    if item.get("event_type") == "SAME_DAY_ACTIVITY_CROSSING"
                ),
                None,
            )
            same_day_price = next(
                (
                    item.get("event_date")
                    for item in diagnostics
                    if item.get("event_type") == "SAME_DAY_PRICE_CROSSING"
                ),
                None,
            )
            repeated_activity = any(
                item.get("event_type") == "REPEATED_ACTIVITY_CROSSING"
                for item in diagnostics
            )
            if chain.get("same_day_activity_crossing") != same_day_activity:
                raise PreflightError(
                    f"CPO chain {chain_id!r} same_day_activity_crossing mismatch"
                )
            if chain.get("same_day_price_crossing") != same_day_price:
                raise PreflightError(
                    f"CPO chain {chain_id!r} same_day_price_crossing mismatch"
                )
            if chain.get("repeated_activity_crossing") is not repeated_activity:
                raise PreflightError(
                    f"CPO chain {chain_id!r} repeated_activity_crossing mismatch"
                )
            expected_opposing = bool(
                price_stage.get(
                    "opposing_price",
                    False if terminal is None else terminal.get("opposing_price", False),
                )
                if price_stage
                else (False if terminal is None else terminal.get("opposing_price", False))
            )
            if chain.get("opposing_price") is not expected_opposing:
                raise PreflightError(f"CPO chain {chain_id!r} opposing_price mismatch")
            if chain.get("observed_through_date") != last_decision_day.isoformat():
                raise PreflightError(f"CPO chain {chain_id!r} observed_through_date mismatch")
            if chain.get("opened_window") != origin_record.get("window"):
                raise PreflightError(f"CPO chain {chain_id!r} opened_window mismatch")
            if chain.get("opened_window") not in ("warmup", "published"):
                raise PreflightError(f"CPO chain {chain_id!r} has invalid opened_window")
            any_published_record = any(
                item.get("window") == "published"
                for item in chain_records
                if item.get("category") != "open_chain"
            )
            expected_crossed = (
                chain.get("opened_window") == "warmup"
                and (any_published_record or chain_id in boundary_open_ids)
            )
            if chain.get("crossed_published_boundary") is not expected_crossed:
                raise PreflightError(
                    f"CPO chain {chain_id!r} crossed_published_boundary mismatch"
                )

            open_at_end = chain.get("open_at_run_end")
            if not isinstance(open_at_end, bool):
                raise PreflightError(f"CPO chain {chain_id!r} open_at_run_end must be boolean")
            if len(terminals) > 1:
                raise PreflightError(f"CPO chain {chain_id!r} has multiple terminal records")
            if chain.get("terminal_event_ids") != [
                item.get("event_id") for item in terminals
            ]:
                raise PreflightError(f"CPO chain {chain_id!r} terminal_event_ids mismatch")
            if open_at_end:
                if arm == "Z":
                    raise PreflightError("CPO arm Z chain cannot remain open at run end")
                if terminals:
                    raise PreflightError(
                        f"CPO open chain {chain_id!r} unexpectedly carries a terminal record"
                    )
                if expected_signal:
                    raise PreflightError(
                        f"CPO open chain {chain_id!r} cannot have emitted a signal"
                    )
                if len(chain_open_records) != 1:
                    raise PreflightError(
                        f"CPO open chain {chain_id!r} must carry exactly one open-chain record"
                    )
                open_chain_record = chain_open_records[0]
                if open_chain_record.get("chain_id") != chain_id:
                    raise PreflightError("CPO open-chain record chain_id mismatch")
                if open_chain_record.get("listing_id") != chain.get("listing_id"):
                    raise PreflightError("CPO open-chain record listing mismatch")
                if chain.get("terminal_status") != "PENDING_AT_RUN_END":
                    raise PreflightError(
                        f"CPO open chain {chain_id!r} must keep terminal_status PENDING_AT_RUN_END"
                    )
                if chain.get("terminal_date") is not None:
                    raise PreflightError(f"CPO open chain {chain_id!r} cannot have a terminal date")
                if chain.get("terminal_window") is not None:
                    raise PreflightError(
                        f"CPO open chain {chain_id!r} cannot have a terminal window"
                    )
                if stage_set == {"ACTIVITY_ONSET"} and arm != "AP":
                    raise PreflightError(f"CPO open chain {chain_id!r} stage set mismatch")
                if stage_set == {"Z_CANDIDATE", "PRICE_CONFIRMATION"}:
                    raise PreflightError(f"CPO open chain {chain_id!r} cannot already have price")
                if "ACTIVITY_ONSET" in by_stage:
                    expected_current_stage = "AWAITING_PRICE_CONFIRMATION"
                elif origin_record.get("event_type") == "Z_CANDIDATE":
                    expected_current_stage = (
                        "AWAITING_PRICE_FROM_Z" if arm == "ZP" else "AWAITING_ACTIVITY_ONSET"
                    )
                else:
                    expected_current_stage = "AWAITING_PRICE_CONFIRMATION"
                if chain.get("current_stage") != expected_current_stage:
                    raise PreflightError(f"CPO open chain {chain_id!r} current_stage mismatch")
                if open_chain_record.get("stage") != expected_current_stage:
                    raise PreflightError("CPO open-chain record stage disagrees with summary")
                if open_chain_record.get("observed_through_date") != last_decision_day.isoformat():
                    raise PreflightError("CPO open-chain record observed_through_date mismatch")
            else:
                if chain_open_records:
                    raise PreflightError(
                        f"terminal CPO chain {chain_id!r} unexpectedly has an open-chain record"
                    )
                if not terminals:
                    raise PreflightError(
                        f"non-open CPO chain {chain_id!r} has no terminal record"
                    )
                terminal = terminals[0]
                terminal_status = terminal.get("event_type")
                if terminal_status not in _TERMINAL_EVENT_TYPES:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} has unsupported terminal {terminal_status!r}"
                    )
                if terminal_status not in allowed_terminals:
                    raise PreflightError(
                        f"CPO arm {arm} chain {chain_id!r} has invalid terminal {terminal_status!r}"
                    )
                if terminal.get("category") != "terminal":
                    raise PreflightError(f"CPO chain {chain_id!r} terminal category mismatch")
                if terminal.get("listing_id") != chain.get("listing_id"):
                    raise PreflightError(f"CPO chain {chain_id!r} terminal listing mismatch")
                if terminal.get("terminal_status") != terminal_status:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} terminal status/event_type mismatch"
                    )
                if terminal.get("terminal_date") != terminal.get("event_date"):
                    raise PreflightError(f"CPO chain {chain_id!r} terminal_date mismatch")
                if terminal.get("signal_emitted") is not False:
                    raise PreflightError("CPO terminal record must not claim signal_emitted")
                if not isinstance(terminal.get("opposing_price"), bool):
                    raise PreflightError("CPO terminal opposing_price must be boolean")
                terminal_date = _parse_date(
                    terminal.get("event_date"), f"CPO chain {chain_id} terminal date"
                )
                if prior_date is not None and terminal_date < prior_date:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} terminal predates its last stage"
                    )
                if chain.get("terminal_status") != terminal_status:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} terminal record disagrees with summary"
                    )
                if chain.get("terminal_date") != terminal.get("event_date"):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} terminal_date disagrees with record"
                    )
                if chain.get("terminal_window") != terminal.get("window"):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} terminal_window disagrees with record"
                    )
                if chain.get("current_stage") != terminal_status:
                    raise PreflightError(
                        f"CPO chain {chain_id!r} current_stage disagrees with terminal"
                    )
                if expected_signal:
                    if terminal_status != expected_signal_terminal:
                        raise PreflightError(
                            f"CPO chain {chain_id!r} signal terminal mismatch"
                        )
                    signal_date = by_stage[expected_signal_stage].get("event_date")
                    if terminal.get("event_date") != signal_date:
                        raise PreflightError(
                            f"CPO chain {chain_id!r} signal terminal date mismatch"
                        )
                elif terminal_status in (
                    "Z_ENTRY",
                    "ACTIVITY_ONSET",
                    "PRICE_CONFIRMED",
                ):
                    raise PreflightError(
                        f"CPO chain {chain_id!r} signal terminal lacks its signal stage"
                    )
                if terminal_status == "PRICE_CONFIRMED" and "PRICE_CONFIRMATION" not in by_stage:
                    raise PreflightError("CPO PRICE_CONFIRMED requires a price stage")
                if terminal_status == "ACTIVITY_ONSET" and "ACTIVITY_ONSET" not in by_stage:
                    raise PreflightError("CPO ACTIVITY_ONSET terminal requires an activity stage")
                if terminal_status == "Z_ENTRY" and "Z_CANDIDATE" not in by_stage:
                    raise PreflightError("CPO Z_ENTRY terminal requires a Z stage")
                if terminal_status == "ACTIVITY_TIMEOUT" and "ACTIVITY_ONSET" in by_stage:
                    raise PreflightError("CPO ACTIVITY_TIMEOUT chain already has an onset")
                if terminal_status == "PRICE_TIMEOUT" and "PRICE_CONFIRMATION" in by_stage:
                    raise PreflightError("CPO PRICE_TIMEOUT chain already has a price stage")
                if terminal_status == "OPPOSING_PRICE_EVENT":
                    if "PRICE_CONFIRMATION" in by_stage:
                        raise PreflightError(
                            "CPO OPPOSING_PRICE_EVENT chain already has a price stage"
                        )
                    if terminal.get("opposing_price") is not True:
                        raise PreflightError(
                            "CPO OPPOSING_PRICE_EVENT terminal must record opposing_price"
                        )
                if terminal_status == "PRICE_TIMEOUT" and terminal.get("opposing_price") is True:
                    raise PreflightError(
                        "CPO PRICE_TIMEOUT cannot carry opposing_price=true"
                    )
                if terminal_status in ("PRICE_TIMEOUT", "OPPOSING_PRICE_EVENT"):
                    if arm in ("ZAP", "AP") and "ACTIVITY_ONSET" not in by_stage:
                        raise PreflightError(
                            "CPO price terminal requires the Activity onset stage"
                        )
                    if arm == "ZP" and "Z_CANDIDATE" not in by_stage:
                        raise PreflightError("CPO ZP price terminal requires a Z stage")

        actual_terminal_counts = {name: 0 for name in _TERMINAL_STATE_NAMES}
        for record in ledger_records:
            if record.get("category") == "terminal":
                terminal_type = record.get("event_type")
                if terminal_type not in actual_terminal_counts:
                    raise PreflightError(
                        f"CPO event terminal has unsupported type {terminal_type!r}"
                    )
                actual_terminal_counts[str(terminal_type)] += 1
        counts = evidence.get("counts")
        if not isinstance(counts, dict):
            raise PreflightError("CPO event evidence counts must be an object")
        open_chains_expected = [
            chain for chain in chains if chain.get("open_at_run_end") is True
        ]
        expected_counts: dict[str, object] = {
            "chain_count": len(chains),
            "stage_event_count": sum(
                1 for item in ledger_records if item.get("category") == "stage"
            ),
            "terminal_event_count": sum(
                1 for item in ledger_records if item.get("category") == "terminal"
            ),
            "diagnostic_event_count": sum(
                1 for item in ledger_records if item.get("category") == "diagnostic"
            ),
            "suppressed_event_count": sum(
                1 for item in ledger_records if item.get("category") == "suppressed"
            ),
            "refractory_event_count": sum(
                1
                for item in ledger_records
                if item.get("category") == "suppressed"
                and item.get("reason") == "REFRACTORY"
            ),
            "boundary_event_count": sum(
                1 for item in ledger_records if item.get("category") == "boundary"
            ),
            "open_chain_count": len(open_chains_expected),
            "open_chain_record_count": len(open_records),
            "signal_emitted_count": sum(
                1 for item in chains if item.get("signal_emitted") is True
            ),
            "terminal_counts": actual_terminal_counts,
        }
        for key, expected in expected_counts.items():
            if counts.get(key) != expected:
                raise PreflightError(f"CPO event evidence counts.{key} mismatch")
        for mirror in (
            "chain_count",
            "stage_event_count",
            "diagnostic_event_count",
            "suppressed_event_count",
            "open_chain_count",
            "signal_emitted_count",
        ):
            if evidence.get(mirror) != counts.get(mirror):
                raise PreflightError(f"CPO event evidence {mirror} mirror mismatch")
        if evidence.get("terminal_counts") != actual_terminal_counts:
            raise PreflightError("CPO event evidence terminal_counts mismatch")
        if counts.get("terminal_counts") != actual_terminal_counts:
            raise PreflightError("CPO event evidence counts.terminal_counts mismatch")

        # Producer mirrors preserve the date/listing/event-id sorted order of
        # event_records, which can differ from ledger_index order.
        expected_diagnostics = [
            item
            for item in records
            if item.get("category") in ("diagnostic", "suppressed", "boundary")
        ]
        if evidence.get("diagnostics") != expected_diagnostics:
            raise PreflightError("CPO event evidence diagnostics mirror mismatch")
        expected_refractory = [
            item
            for item in records
            if item.get("category") == "suppressed" and item.get("reason") == "REFRACTORY"
        ]
        if evidence.get("refractory_records") != expected_refractory:
            raise PreflightError("CPO event evidence refractory_records mirror mismatch")
        if evidence.get("open_chains") != open_chains_expected:
            raise PreflightError("CPO event evidence open_chains mirror mismatch")
        open_by_chain: dict[str, dict[str, object]] = {}
        for item in open_records:
            chain_id = item.get("chain_id")
            if not isinstance(chain_id, str) or chain_id in open_by_chain:
                raise PreflightError("CPO open-chain records are not one-per-chain")
            open_by_chain[chain_id] = item
        if len(open_by_chain) != len(open_chains_expected):
            raise PreflightError("CPO open-chain record count mismatch")
        expected_open_chain_records = [
            open_by_chain[str(chain["chain_id"])] for chain in open_chains_expected
        ]
        if evidence.get("open_chain_records") != expected_open_chain_records:
            raise PreflightError("CPO event evidence open_chain_records mirror mismatch")

    def _validate_legacy_evidence(
        self,
        *,
        strategy_run_id: str,
        plugin_id: str,
        plugin_version: str,
        evidence: dict[str, object],
        full_row: bool,
        run_params: dict[str, object],
        run_universe: dict[str, object],
        run_universe_dataset_id: object,
        run_commit: str | None,
        run_artifact: str | None,
        run_contract: str | None,
    ) -> None:
        if evidence.get("strategy_family") != plugin_id:
            raise PreflightError("legacy CPO event family does not match StrategyRun plugin")
        if evidence.get("strategy_run_id") is not None and (
            evidence.get("strategy_run_id") != strategy_run_id
        ):
            raise PreflightError("legacy CPO event evidence strategy_run_id mismatch")
        if evidence.get("plugin_id") is not None and evidence.get("plugin_id") != plugin_id:
            raise PreflightError("legacy CPO event evidence plugin_id mismatch")
        if evidence.get("plugin_version") is not None and (
            evidence.get("plugin_version") != plugin_version
        ):
            raise PreflightError("legacy CPO event evidence plugin_version mismatch")
        arm = evidence.get("arm")
        if arm is not None and arm not in _LEGACY_ARMS:
            raise PreflightError(f"unsupported legacy CPO arm {arm!r}")
        seen: set[tuple[str, str]] = set()
        for collection, expected_type in (
            ("activity_triggers", "ACTIVITY_TRIGGER"),
            ("candidate_events", "DETECTOR_CANDIDATE"),
        ):
            values = evidence.get(collection)
            if not isinstance(values, list):
                raise PreflightError(f"legacy CPO event evidence {collection!r} must be a list")
            for item in values:
                if not isinstance(item, dict):
                    raise PreflightError(f"legacy CPO event evidence {collection} has non-object")
                if item.get("event_type") != expected_type:
                    raise PreflightError(
                        f"legacy CPO {collection} contains unexpected "
                        f"event_type {item.get('event_type')!r}"
                    )
                event_id = item.get("event_id")
                if not isinstance(event_id, str) or not event_id:
                    raise PreflightError("legacy CPO event has no event_id")
                if not isinstance(item.get("listing_id"), str) or not item.get("listing_id"):
                    raise PreflightError(f"legacy CPO event {event_id!r} has no listing_id")
                _parse_date(item.get("event_date"), f"legacy event {event_id} date")
                key = (expected_type, event_id)
                if key in seen:
                    raise PreflightError(f"duplicate legacy CPO event identity {key!r}")
                seen.add(key)
                if item.get("strategy_run_id") not in (None, strategy_run_id):
                    raise PreflightError("legacy CPO event strategy_run_id mismatch")
                if item.get("arm") is not None and arm is not None and item.get("arm") != arm:
                    raise PreflightError("legacy CPO event arm mismatch")
        if not full_row:
            return
        if evidence.get("params") is not None and run_params != evidence.get("params"):
            raise PreflightError("legacy CPO event params mismatch")
        if evidence.get("universe_manifest") is not None and _canonical_sha256(
            run_universe
        ) != _canonical_sha256(evidence.get("universe_manifest")):
            raise PreflightError("legacy CPO event universe manifest mismatch")
        if evidence.get("strategy_repo_commit_hash") is not None and (
            evidence.get("strategy_repo_commit_hash") != run_commit
        ):
            raise PreflightError("legacy CPO event commit identity mismatch")
        if evidence.get("plugin_artifact_sha256") is not None and (
            evidence.get("plugin_artifact_sha256") != run_artifact
        ):
            raise PreflightError("legacy CPO event artifact identity mismatch")
        if evidence.get("contract_version") is not None and (
            evidence.get("contract_version") != run_contract
        ):
            raise PreflightError("legacy CPO event contract identity mismatch")

    def read_strategy_run_params(self, strategy_run_id: str) -> dict[str, object]:
        """The StrategyRun's frozen ``params`` — what a plugin factory is built with.

        Read-only, like every other method here. A Plugin loaded from the
        pinned artifact must be constructed with the same parameters the
        StrategyRun recorded, or it is a different plugin.
        """
        row = queries.read_strategy_run_params_row(self.db_url, strategy_run_id)
        if row is None:
            raise PreflightError(f"strategy_run {strategy_run_id!r} not found")
        params = row[0]
        return dict(params) if isinstance(params, dict) else {}

    def read(self, strategy_run_id: str) -> SignalDataset:
        head, rows, day_rows, selection_rows = queries.read_signal_dataset_bundle(
            self.db_url,
            strategy_run_id,
            v2_schema_version=SIGNAL_DATASET_SCHEMA_VERSION_V2,
        )
        if head is None:
            raise PreflightError(f"strategy_run {strategy_run_id!r} not found")
        schema_version, expected_hash, expected_count = head
        if schema_version not in (
            SIGNAL_DATASET_SCHEMA_VERSION,
            SIGNAL_DATASET_SCHEMA_VERSION_V2,
        ):
            raise PreflightError(
                f"unsupported signal dataset schema_version {schema_version!r}"
            )
        if schema_version == SIGNAL_DATASET_SCHEMA_VERSION:
            day_rows = []
            selection_rows = []

        signals = [
            Signal(
                strategy_run_id=strategy_run_id,
                listing_id=r[1],
                signal_date=r[2],
                action=SignalAction(r[3]),
                score=None if r[4] is None else float(r[4]),
                reason=r[5],
            )
            for r in rows
        ]

        if len(signals) != expected_count:
            raise PreflightError(
                f"row_count mismatch: header={expected_count} actual={len(signals)}"
            )

        selections = [
            Selection(
                signal_date=row[0],
                listing_id=row[1],
                rank=row[2],
                score=None if row[3] is None else float(row[3]),
            )
            for row in selection_rows
        ]
        decision_days = [row[0] for row in day_rows]

        dataset = SignalDataset.of(
            signals,
            strategy_run_id,
            schema_version,
            selections=selections,
            decision_days=decision_days,
        )
        actual_hash = dataset.content_hash()
        if actual_hash != expected_hash:
            raise PreflightError(
                f"content_hash mismatch: stored={expected_hash[:12]} "
                f"recomputed={actual_hash[:12]}"
            )
        return dataset


class RunConflictError(Exception):
    """An existing backtest_run_id was re-published with different content."""


@dataclass(frozen=True)
class RunPublication:
    """Outcome of publishing a BacktestRun.

    ``published``        — the run id was new; identity, manifest and (when
                           supplied) execution facts were inserted.
    ``duplicate``        — the same run id already holds a byte-identical result;
                           nothing was written (idempotent re-publication).
    A differing result for an existing run id raises ``RunConflictError``: a
    completed run is never overwritten, corrections use a new run id.
    """

    backtest_run_id: str
    outcome: str
    result_content_hash: str


def build_run_publish_rows(
    run: BacktestRun,
    manifest: RunManifest,
    digest: str,
) -> tuple[tuple[object, ...], tuple[object, ...]]:
    """Build primitive rows for the backtest_run and run_manifest inserts."""
    total_return = None
    if manifest.final_equity is not None and manifest.initial_cash:
        total_return = (Decimal(manifest.final_equity) - Decimal(manifest.initial_cash)) / Decimal(
            manifest.initial_cash
        )
    market_fp = manifest.input_fingerprints[0].content_hash if manifest.input_fingerprints else None
    run_row = (
        run.backtest_run_id,
        run.strategy_run_ref.strategy_run_id,
        run.strategy_run_ref.schema_version,
        run.strategy_run_ref.content_hash,
        run.strategy_run_ref.plugin_artifact_hash,
        run.strategy_run_ref.strategy_repo_commit,
        uuid.UUID(manifest.listing_id) if manifest.listing_id else None,
        manifest.universe_tag,
        manifest.universe_size or None,
        manifest.start_date,
        manifest.end_date,
        Decimal(manifest.initial_cash),
        None if manifest.final_cash is None else Decimal(manifest.final_cash),
        None if manifest.final_equity is None else Decimal(manifest.final_equity),
        None if total_return is None else Decimal(total_return),
        market_fp,
        run.signal_dataset_fingerprint,
        manifest.replayability.value,
    )
    manifest_row = (
        manifest.backtest_run_id,
        manifest.to_dict(),
        [fp.to_dict() for fp in manifest.input_fingerprints],
        manifest.signal_count,
        manifest.order_count,
        manifest.fill_count,
        manifest.rejected_count,
        manifest.trade_count,
        manifest.exit_event_count,
        manifest.deviation_count,
        manifest.equity_point_count,
        manifest.ledger_entry_count,
        manifest.execution_engine,
        manifest.execution_semantics,
        manifest.fill_policy,
        digest,
        manifest.finished_at,
    )
    return run_row, manifest_row


def write_backtest_run(
    db_url: str,
    run: BacktestRun,
    manifest: RunManifest,
) -> RunPublication:
    """Publish BacktestRun identity + frozen RunManifest into backtest.* once.

    Write-once. The database rejects mutation of these tables (warehouse revision
    0008), so the decision happens before writing: identical content is reported
    as a duplicate, conflicting content raises ``RunConflictError``.
    """
    digest = result_content_hash(manifest)
    run_row, manifest_row = build_run_publish_rows(run, manifest, digest)
    try:
        outcome = publish_backtest_run_bundle(
            db_url,
            backtest_run_id=manifest.backtest_run_id,
            digest=digest,
            run_row=run_row,
            manifest_row=manifest_row,
        )
    except RunRecordConflictError as exc:
        raise RunConflictError(str(exc)) from exc
    return RunPublication(manifest.backtest_run_id, outcome, digest)
