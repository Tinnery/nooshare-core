"""Persisted StrategyRun identity readback and verification (R2.2 / D8).

A digest computed in memory proves what the writer intended, not what was
stored. This module therefore reads the published row back and recomputes every
identity under the same declared serialization before it reports a pass
(Noos verification-boundary §4 Persistence-Aware Digest).

It owns no writes. Scope read: ``strategy_lab.strategy_run``,
``strategy_lab.experiment_definition``, ``strategy_lab.experiment_variant_definition``,
``strategy_lab.universe_dataset``, ``strategy_lab.signal_dataset``. It also
probes ``backtest.signal_evaluation_run`` / ``backtest.backtest_run`` read-only
to establish which evaluation paths exist for a run; when those tables are not
reachable the paths are reported unknown and any comparison that needs them is
BLOCKED rather than assumed available.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from nooshare_core.strategy.experiments.comparison import (
    PORTFOLIO_BACKTEST,
    SIGNAL_EVALUATION,
    RunEvidence,
    classify_input_identities,
)
from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_COMPLETE,
    IDENTITY_INCOMPLETE_LEGACY_SCOPE,
    IDENTITY_INCOMPLETE_NO_EXPERIMENT,
    ResearchPlan,
    canonical_json,
)
from nooshare_core.strategy.theses.thesis import params_sha256
from nooshare_core.warehouse.repositories.strategy import identity_queries as queries

PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "BLOCKED"
NOT_RUN = "NOT_RUN"

_RUN_COLUMNS = (
    "strategy_run_id, experiment_id, variant_id, plugin_id, plugin_version, "
    "strategy_repo_commit_hash, plugin_artifact_sha256, contract_version, "
    "identity_verification, params, param_schema_version, universe, "
    "universe_dataset_id, input_fingerprints, signal_dataset_schema_version, "
    "signal_dataset_content_hash, signal_dataset_row_count, status, result_summary"
)


@dataclass(frozen=True)
class CheckResult:
    """One verification check with its own four-state outcome."""

    name: str
    status: str
    detail: str = ""

    def report(self) -> dict[str, str]:
        return {"check": self.name, "status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class IdentityVerificationReport:
    """The whole readback verdict for one persisted StrategyRun."""

    strategy_run_id: str
    checks: tuple[CheckResult, ...]

    @property
    def counts(self) -> dict[str, int]:
        return {
            "passed": sum(1 for item in self.checks if item.status == PASS),
            "skipped": sum(1 for item in self.checks if item.status == NOT_RUN),
            "failed": sum(1 for item in self.checks if item.status == FAIL),
            "not_run": 0,
            "blocked": sum(1 for item in self.checks if item.status == BLOCKED),
        }

    @property
    def verified(self) -> bool:
        """True only when every check that could run, passed."""
        return all(item.status in (PASS, NOT_RUN) for item in self.checks) and any(
            item.status == PASS for item in self.checks
        )

    def report(self) -> dict[str, Any]:
        return {
            "strategy_run_id": self.strategy_run_id,
            "verified": self.verified,
            "counts": self.counts,
            "checks": [item.report() for item in self.checks],
        }


def _loads(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if value is None:
        return None
    return json.loads(value)


def read_strategy_run(db_url: str, strategy_run_id: str) -> Mapping[str, Any] | None:
    """Read one published StrategyRun row back, exactly as stored."""
    return queries.read_strategy_run_row(db_url, strategy_run_id)


def verify_strategy_run_identity(
    db_url: str, strategy_run_id: str
) -> IdentityVerificationReport:
    """Recompute every stored identity from the persisted row and its references."""
    row = read_strategy_run(db_url, strategy_run_id)
    if row is None:
        return IdentityVerificationReport(
            strategy_run_id,
            (CheckResult("strategy_run_row", BLOCKED, "no such strategy_run_id in strategy_lab"),),
        )

    checks: list[CheckResult] = []
    summary = _loads(row["result_summary"]) or {}
    stored_plan = summary.get("research_plan")
    stored_plan_hash = summary.get("research_plan_sha256")
    completeness = summary.get("identity_completeness")

    # 1. terminal published state
    checks.append(CheckResult(
        "run_status_terminal",
        PASS if row["status"] == "COMPLETED" else FAIL,
        f"status={row['status']}",
    ))

    # 2/3. plan content and hash, recomputed from what is stored
    plan: ResearchPlan | None = None
    if stored_plan is None:
        reason = (
            "legacy run: no ResearchPlan was stored (identity incomplete, not comparable)"
            if completeness in (None, IDENTITY_INCOMPLETE_LEGACY_SCOPE, IDENTITY_INCOMPLETE_NO_EXPERIMENT)
            else "result_summary carries no research_plan"
        )
        checks.append(CheckResult("research_plan_stored", NOT_RUN, reason))
        checks.append(CheckResult("research_plan_hash_readback", NOT_RUN, "no stored plan to recompute"))
    else:
        try:
            recomputed_text_hash = _hash_of(stored_plan)
            plan = ResearchPlan.from_mapping(stored_plan)
        except (ValueError, TypeError) as exc:
            checks.append(CheckResult("research_plan_stored", FAIL, f"stored plan does not parse: {exc}"))
            checks.append(CheckResult("research_plan_hash_readback", NOT_RUN, "plan did not parse"))
        else:
            checks.append(CheckResult("research_plan_stored", PASS,
                                      f"schema_version={plan.schema_version}"))
            if stored_plan_hash is None:
                checks.append(CheckResult(
                    "research_plan_hash_readback", FAIL,
                    "a plan is stored without its hash; the identity cannot be re-verified",
                ))
            else:
                same_text = recomputed_text_hash == stored_plan_hash
                same_roundtrip = plan.sha256() == stored_plan_hash
                checks.append(CheckResult(
                    "research_plan_hash_readback",
                    PASS if (same_text and same_roundtrip) else FAIL,
                    f"stored={stored_plan_hash} recomputed_from_stored_text={recomputed_text_hash} "
                    f"recomputed_from_parsed_plan={plan.sha256()}",
                ))

    # 4. parameter digest recomputed from stored canonical params
    params = _loads(row["params"]) or {}
    recomputed_params = params_sha256(params)
    stored_params_hash = summary.get("params_sha256")
    if stored_params_hash is None:
        checks.append(CheckResult("params_sha256_readback", NOT_RUN, "result_summary has no params_sha256"))
    else:
        checks.append(CheckResult(
            "params_sha256_readback",
            PASS if recomputed_params == stored_params_hash else FAIL,
            f"stored={stored_params_hash} recomputed={recomputed_params}",
        ))

    # 5-9. Experiment / Variant binding, read from both sides explicitly
    experiment_id, variant_id = row["experiment_id"], row["variant_id"]
    if (experiment_id is None) != (variant_id is None):
        checks.append(CheckResult(
            "variant_binding_paired", FAIL,
            f"experiment_id={experiment_id!r} variant_id={variant_id!r} must appear as a pair",
        ))
    elif experiment_id is None:
        checks.append(CheckResult(
            "variant_binding_paired", NOT_RUN,
            "ad-hoc run: no Experiment/Variant binding, identity incomplete by design",
        ))
    else:
        checks.append(CheckResult("variant_binding_paired", PASS,
                                  f"experiment={experiment_id} variant={variant_id}"))
        variant_row = queries.read_variant_row(db_url, variant_id)
        if variant_row is None:
            checks.append(CheckResult("variant_reference", FAIL,
                                      f"variant {variant_id!r} is not in experiment_variant_definition"))
        else:
            checks.append(CheckResult("variant_reference", PASS, "variant row present"))
            checks.append(CheckResult(
                "variant_belongs_to_experiment",
                PASS if variant_row[0] == experiment_id else FAIL,
                f"variant.experiment_id={variant_row[0]} run.experiment_id={experiment_id}",
            ))
            variant_params = _loads(variant_row[4]) or {}
            checks.append(CheckResult(
                "variant_params_match_run",
                PASS if canonical_json(variant_params) == canonical_json(params) else FAIL,
                "a run may not override Variant parameters and still claim the Variant",
            ))
            checks.append(CheckResult(
                "variant_params_sha256_match",
                PASS if variant_row[5] == recomputed_params else FAIL,
                f"variant.params_sha256={variant_row[5]} recomputed_from_run_params={recomputed_params}",
            ))
            checks.append(CheckResult(
                "variant_plugin_identity_match",
                PASS if (variant_row[1] == row["plugin_id"] and variant_row[2] == row["plugin_version"])
                else FAIL,
                f"variant=({variant_row[1]}, {variant_row[2]}) run=({row['plugin_id']}, {row['plugin_version']})",
            ))
            checks.append(CheckResult(
                "variant_param_schema_version_match",
                PASS if variant_row[3] == row["param_schema_version"] else FAIL,
                f"variant={variant_row[3]} run={row['param_schema_version']}",
            ))

    # 10. Universe Dataset identity, read back from the dataset row
    universe = _loads(row["universe"]) or {}
    dataset_id = row["universe_dataset_id"]
    if dataset_id is None:
        checks.append(CheckResult("universe_dataset_readback", NOT_RUN,
                                  "legacy static universe: no published dataset identity"))
    else:
        dataset_row = queries.read_universe_dataset_row(db_url, str(dataset_id))
        if dataset_row is None:
            checks.append(CheckResult("universe_dataset_readback", FAIL,
                                      f"universe_dataset {dataset_id} is not published"))
        else:
            manifest_hash = universe.get("membership_content_hash")
            agrees = manifest_hash == dataset_row[0]
            checks.append(CheckResult(
                "universe_dataset_readback",
                PASS if agrees else FAIL,
                f"dataset.membership_content_hash={dataset_row[0]} run_manifest={manifest_hash}",
            ))
            if plan is not None:
                checks.append(CheckResult(
                    "plan_universe_matches_dataset",
                    PASS if (plan.universe.dataset_id == str(dataset_id)
                             and plan.universe.content_hash == dataset_row[0]) else FAIL,
                    f"plan=({plan.universe.dataset_id}, {plan.universe.content_hash}) "
                    f"stored=({dataset_id}, {dataset_row[0]})",
                ))

    # 11. Signal Dataset row count recomputed from the persisted rows
    actual_rows = queries.count_signal_dataset_rows(db_url, strategy_run_id)
    checks.append(CheckResult(
        "signal_dataset_row_count_readback",
        PASS if actual_rows == row["signal_dataset_row_count"] else FAIL,
        f"stored={row['signal_dataset_row_count']} persisted_rows={actual_rows}",
    ))
    checks.append(CheckResult(
        "signal_dataset_content_hash_shape",
        PASS if _is_sha256(row["signal_dataset_content_hash"]) else FAIL,
        f"content_hash={row['signal_dataset_content_hash']!r}",
    ))

    # 12. declared identity completeness must be present and honest
    if completeness is None:
        checks.append(CheckResult("identity_completeness_recorded", FAIL,
                                  "result_summary does not record identity_completeness"))
    elif completeness == IDENTITY_COMPLETE and plan is None:
        checks.append(CheckResult("identity_completeness_recorded", FAIL,
                                  "run claims COMPLETE identity without a stored plan"))
    else:
        checks.append(CheckResult("identity_completeness_recorded", PASS,
                                  f"identity_completeness={completeness}"))

    return IdentityVerificationReport(strategy_run_id, tuple(checks))


def _hash_of(payload: Any) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _is_commit_sha(value: Any) -> bool:
    """A git commit digest: 40 lowercase hex chars (64 tolerated for SHA-256 repos)."""
    return (
        isinstance(value, str)
        and len(value) in (40, 64)
        and all(char in "0123456789abcdef" for char in value)
    )


def _path_config_identities(db_url: str, strategy_run_id: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """Read each evaluation path's configuration identity from its OWN records.

    Signal Evaluation identity comes from ``backtest.signal_evaluation_run``
    (price convention, reference basis, horizons, universe tag); Portfolio
    Backtest identity comes from ``backtest.backtest_run`` plus the published
    ``execution_semantics`` in ``backtest.run_manifest``. A StrategyRun
    ``result_summary`` field is never accepted as evidence of either.

    Returns the identities keyed by path, and the reasons a path could not be
    established (absent rows, or rows that disagree with each other).
    """
    identities: dict[str, str] = {}
    problems: list[str] = []
    try:
        eval_rows, backtest_rows = queries.read_path_config_rows(db_url, strategy_run_id)
    except queries.IdentityQueryError as exc:
        return {}, (f"evaluation path records are unreadable: {exc}",)

    if eval_rows:
        digests = {_digest({
            "price_convention": row[0], "reference_basis": row[1],
            "horizons": _loads(row[2]), "universe_tag": row[3],
        }) for row in eval_rows}
        if len(digests) != 1:
            problems.append(
                f"{SIGNAL_EVALUATION}: {len(eval_rows)} persisted evaluation runs declare "
                f"{len(digests)} different configurations; the path identity is ambiguous"
            )
        else:
            identities[SIGNAL_EVALUATION] = digests.pop()
    if backtest_rows:
        digests = {_digest({
            "initial_cash": str(row[1]), "execution_semantics": _loads(row[2]),
        }) for row in backtest_rows}
        if len(digests) != 1:
            problems.append(
                f"{PORTFOLIO_BACKTEST}: {len(backtest_rows)} persisted backtest runs declare "
                f"{len(digests)} different execution configurations; the path identity is ambiguous"
            )
        else:
            identities[PORTFOLIO_BACKTEST] = digests.pop()
        if any(row[2] is None for row in backtest_rows):
            problems.append(
                f"{PORTFOLIO_BACKTEST}: a persisted backtest run has no run_manifest "
                "execution_semantics, so its execution configuration is only partly evidenced"
            )
            identities.pop(PORTFOLIO_BACKTEST, None)
    return identities, tuple(problems)


def _digest(payload: Any) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def evaluation_paths_for_run(db_url: str, strategy_run_id: str) -> tuple[str, ...]:
    """Which evaluation paths actually have a persisted result for this run.

    Read-only probe of Backtest's own schemas. An unreachable table means the
    path is unknown, and a comparison that needs it is BLOCKED — never assumed.
    """
    available: list[str] = []
    for path, key in (
        (SIGNAL_EVALUATION, "signal_evaluation"),
        (PORTFOLIO_BACKTEST, "portfolio_backtest"),
    ):
        try:
            found = queries.count_evaluation_path_rows(
                db_url, path=key, strategy_run_id=strategy_run_id
            )
        except queries.IdentityQueryError:
            continue
        if found:
            available.append(path)
    return tuple(available)


def run_evidence_from_db(
    db_url: str,
    strategy_run_id: str,
    *,
    available_paths: Sequence[str] | None = None,
) -> RunEvidence:
    """Build comparison evidence strictly from persisted rows."""
    row = read_strategy_run(db_url, strategy_run_id)
    if row is None:
        return RunEvidence(
            strategy_run_id=strategy_run_id,
            experiment_id=None,
            variant_id=None,
            plan=None,
            plan_sha256=None,
            identity_completeness="MISSING_RUN",
            missing_evidence=("strategy_run row is not persisted",),
        )

    summary = _loads(row["result_summary"]) or {}
    stored_plan = summary.get("research_plan")
    plan: ResearchPlan | None = None
    if isinstance(stored_plan, Mapping):
        try:
            plan = ResearchPlan.from_mapping(stored_plan)
        except (ValueError, TypeError):
            plan = None

    universe = _loads(row["universe"]) or {}
    fingerprints = _loads(row["input_fingerprints"]) or []
    params = _loads(row["params"]) or {}
    # The controlled value comes from the run's ACTUAL persisted parameters.
    common, derived_tuple = classify_input_identities(plan, fingerprints,
                                                      actual_values=params)
    derived = list(derived_tuple)

    missing: list[str] = []
    path_configs, path_problems = _path_config_identities(db_url, strategy_run_id)
    missing.extend(path_problems)
    if plan is None:
        missing.append("no parseable ResearchPlan is stored")
    if not _is_commit_sha(row["strategy_repo_commit_hash"]):
        missing.append("strategy code SHA is not a valid git commit digest")

    paths = (tuple(available_paths) if available_paths is not None
             else evaluation_paths_for_run(db_url, strategy_run_id))

    return RunEvidence(
        strategy_run_id=str(row["strategy_run_id"]),
        experiment_id=row["experiment_id"],
        variant_id=row["variant_id"],
        plan=plan,
        plan_sha256=summary.get("research_plan_sha256"),
        identity_completeness=str(summary.get("identity_completeness") or "UNRECORDED"),
        plugin_id=row["plugin_id"],
        plugin_version=row["plugin_version"],
        code_sha=row["strategy_repo_commit_hash"],
        universe_dataset_id=(None if row["universe_dataset_id"] is None
                             else str(row["universe_dataset_id"])),
        universe_content_hash=universe.get("membership_content_hash"),
        common_inputs=common,
        derived_inputs=tuple(derived),
        output_identity=row["signal_dataset_content_hash"],
        path_config_sha256=path_configs,
        available_paths=paths,
        missing_evidence=tuple(missing),
        variant_params=params,
        persisted_path_configs=tuple(sorted(path_configs)),
    )



