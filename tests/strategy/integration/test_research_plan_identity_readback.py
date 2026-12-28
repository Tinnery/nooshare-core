"""R2.2 / R2.4 — persisted identity readback over a disposable PostgreSQL.

The digest is recomputed from what the database actually stored, under the same
declared canonicalization (Noos verification-boundary §4): a JSONB round trip
reorders keys and normalizes numbers, so an in-memory hash proves nothing about
the published row. Every prohibition is verified by attempting it (§1).

Runs on the disposable database built by this repo's own integration bootstrap
(Warehouse migration chain); skipped — never passed — when PostgreSQL or the
sibling checkout is unavailable, and failed under ``BACKTEST_REQUIRE_DB=1``.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import psycopg
import pytest
from psycopg.types.json import Jsonb

from nooshare_core.strategy.experiments.comparison import (
    PORTFOLIO_BACKTEST,
    SIGNAL_EVALUATION,
    ComparisonStatus,
    compare_runs,
)
from nooshare_core.strategy.experiments.identity import (
    evaluation_paths_for_run,
    read_strategy_run,
    run_evidence_from_db,
    verify_strategy_run_identity,
)
from nooshare_core.strategy.experiments.persistence import (
    create_experiment,
    create_experiment_variant,
)
from nooshare_core.strategy.experiments.research_plan import (
    IDENTITY_COMPLETE,
    ResearchPlan,
    resolve_plan,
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
from tests.strategy.integration.conftest import warehouse_db  # noqa: F401  (fixture)

PLUGIN_ARTIFACT = "a1" * 32
DATASET_ID = "989b7b27-7bb7-404f-b636-81d05b8e2d7f"


def _plan(period: int) -> ResearchPlan:
    """The Experiment's common plan, declaring the REAL catalogued plugin identity.

    A plan that names a plugin version the Thesis Catalog does not have is refused
    by the per-run conformance check — which is the point of that check, so the
    fixture takes the identity from the catalog instead of hardcoding one.
    """
    from nooshare_core.strategy.theses import catalog

    spec = catalog.resolve("zscore-topn")
    payload = plan_mapping()
    payload["features"][0]["period"] = period
    payload["strategy_identity"] = {
        "plugin_id": spec.plugin_id,
        "plugin_version": spec.plugin_version,
        "code_sha": CODE_SHA,
    }
    return ResearchPlan.from_mapping(payload)


def _insert_run(
    db_url: str,
    *,
    strategy_run_id: str,
    plan: ResearchPlan | None,
    experiment_id: str | None,
    variant_id: str | None,
    variant=None,
    params: dict | None = None,
    params_sha256: str | None = None,
    universe_hash: str = UNIVERSE_HASH,
    row_count: int = 2,
    status: str = "COMPLETED",
    completeness: str | None = IDENTITY_COMPLETE,
    feature_identity: str = FEATURE_HASH_PERIOD_5,
) -> None:
    """Write one StrategyRun row the way the production writer's columns require.

    The run row is inserted directly because this test verifies the *readback*
    contract over a JSONB round trip; the production write path itself is
    covered by ``test_universe_to_signal_chain`` / ``test_zscore_topn_chain``.
    """
    summary: dict = {
        "params_sha256": params_sha256 or ("0" * 64),
    }
    if plan is not None:
        summary["research_plan"] = json.loads(plan.canonical_json())
        summary["research_plan_sha256"] = plan.sha256()
    if completeness is not None:
        summary["identity_completeness"] = completeness
    universe = {
        "source": "universe_dataset",
        "universe_dataset_id": DATASET_ID,
        "membership_content_hash": universe_hash,
        "tag": f"universe_dataset[5309]:{universe_hash[:16]}",
    }
    # A Variant-bound run must satisfy strategy_lab.validate_strategy_run_variant_binding:
    # plugin identity, param schema version, canonical params and params_sha256 all
    # come from the immutable Variant definition, never from this test's literals.
    plugin_id = variant.plugin_id if variant is not None else "zscore-topn"
    plugin_version = variant.plugin_version if variant is not None else "1.4.0"
    param_schema_version = variant.param_schema_version if variant is not None else "3"
    with psycopg.connect(db_url) as conn:
        conn.execute(
            """
            INSERT INTO strategy_lab.strategy_run (
                strategy_run_id, experiment_id, variant_id, plugin_id, plugin_version,
                strategy_repo_commit_hash, plugin_artifact_sha256, contract_version,
                identity_verification, params, param_schema_version, universe,
                universe_dataset_id, input_fingerprints, signal_dataset_schema_version,
                signal_dataset_content_hash, signal_dataset_row_count, status,
                result_summary, started_at, finished_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s
            )
            """,
            (
                strategy_run_id, experiment_id, variant_id, plugin_id, plugin_version,
                CODE_SHA, PLUGIN_ARTIFACT, "2", "VERIFIED",
                Jsonb(params if params is not None else (variant.params if variant else {"period": 5})),
                param_schema_version, Jsonb(universe), DATASET_ID,
                Jsonb([
                    {"kind": "market", "source_product": "market.daily_bar_hfq",
                     "listing_id": "universe[5309]", "date_range": ["2024-01-02", "2024-06-28"],
                     "row_count": 1000, "content_hash": MARKET_HASH},
                    {"kind": "feature", "source_product": "indicators.listing_zscore",
                     "listing_id": "universe[5309]", "date_range": ["2024-01-02", "2024-06-28"],
                     "row_count": 900,
                     "content_hash": feature_identity},
                ]),
                "signal-dataset/1", "9" * 64, row_count, status,
                Jsonb(summary), datetime.now(timezone.utc), datetime.now(timezone.utc),
            ),
        )
        for ordinal in range(row_count):
            conn.execute(
                """
                INSERT INTO strategy_lab.signal_dataset (
                    strategy_run_id, signal_id, listing_id, signal_date, signal_type,
                    score, schema_version, ordinal
                ) VALUES (%s, %s, %s, %s, 'ENTRY', %s, 'signal-dataset/1', %s)
                """,
                (strategy_run_id, f"{strategy_run_id}-{ordinal}",
                 "11111111-1111-4111-8111-111111111111", date(2024, 1, 2 + ordinal),
                 1.5, ordinal),
            )




def _insert_evaluation(db_url: str, strategy_run_id: str, evaluation_run_id: str,
                       horizons: list[int] | None = None) -> None:
    """Persist a real Signal Evaluation row: the path's identity source."""
    with psycopg.connect(db_url) as conn:
        conn.execute(
            """
            INSERT INTO backtest.signal_evaluation_run (
                evaluation_run_id, strategy_run_id, strategy_run_schema_version,
                strategy_run_content_hash, price_convention, reference_basis, horizons,
                universe_tag, universe_size, start_date, end_date, signal_count,
                row_count, replayability, created_at
            ) VALUES (%s, %s, 'signal-dataset/1', %s, 'hfq_research', 'decision_close',
                      %s, 'universe_dataset[5309]', 5309, '2024-01-02', '2024-06-28',
                      10, 100, 'LIMITED', %s)
            """,
            (evaluation_run_id, strategy_run_id, "9" * 64,
             Jsonb(horizons or [1, 5, 10, 20]), datetime.now(timezone.utc)),
        )


def _insert_universe_dataset(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        conn.execute(
            """
            INSERT INTO strategy_lab.universe_dataset (
                universe_dataset_id, definition_id, definition_version, definition_sha256,
                start_date, end_date, temporal_semantics, membership_content_hash,
                member_interval_count, distinct_listing_count, builder_semantics_version,
                strategy_repo_commit_hash
            ) VALUES (%s, 'a-share-common-stocks', '1', %s, '2023-01-03', '2025-12-31',
                      'valid_time', %s, 5309, 5309, 'v1', %s)
            ON CONFLICT DO NOTHING
            """,
            (DATASET_ID, "b" * 64, UNIVERSE_HASH, CODE_SHA),
        )


@pytest.fixture(scope="module")
def experiment_and_variants(warehouse_db: str):  # noqa: F811
    """One Experiment carrying a versioned plan, and two period Variants."""
    plan5 = _plan(5)
    scope = {"research_plan": json.loads(plan5.canonical_json())}
    experiment = create_experiment(
        warehouse_db,
        experiment_key="r2-period-comparison",
        name="ZScore Period Comparison",
        research_question="Does the z-score lookback period change ranking quality?",
        hypothesis="Period 5 underperforms period 20 net of costs.",
        comparison_dimensions=("period",),
        research_scope=scope,
    )
    variant5 = create_experiment_variant(
        warehouse_db,
        experiment_id=experiment.experiment_id,
        variant_key="period-5",
        name="period 5",
        plugin_id="zscore-topn",
        params={"period": 5, "entry_threshold": 2.0, "top_n": 10, "cooldown_days": 5,
                "stop_loss_pct": -0.08, "max_positions": 3, "hold_days": 5,
                "verification_window_days": 7, "zscore_type": "close"},
        change_description="baseline period",
    )
    _insert_universe_dataset(warehouse_db)
    return experiment, variant5, plan5


def test_persisted_plan_hash_survives_the_jsonb_round_trip(
    warehouse_db: str, experiment_and_variants  # noqa: F811
) -> None:
    experiment, variant, plan = experiment_and_variants
    _insert_run(warehouse_db, strategy_run_id="srun-r2-readback", plan=plan,
                experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
                variant=variant, params=variant.params, params_sha256=variant.params_sha256)

    report = verify_strategy_run_identity(warehouse_db, "srun-r2-readback")
    failed = [check for check in report.checks if check.status == "FAIL"]
    assert not failed, [(c.name, c.detail) for c in failed]
    assert report.verified, report.report()
    by_name = {check.name: check for check in report.checks}
    assert by_name["research_plan_hash_readback"].status == "PASS"
    assert by_name["signal_dataset_row_count_readback"].status == "PASS"
    assert by_name["universe_dataset_readback"].status == "PASS"
    assert by_name["variant_params_match_run"].status == "PASS"


@pytest.mark.parametrize(
    "attack, expected_check",
    [
        ("plan_content", "research_plan_hash_readback"),
        ("plan_hash", "research_plan_hash_readback"),
        ("params_adhoc", "params_sha256_readback"),
        ("universe_hash", "universe_dataset_readback"),
        ("dataset_rows", "signal_dataset_row_count_readback"),
    ],
)
def test_tampering_with_stored_identity_is_detected(
    warehouse_db: str, experiment_and_variants, attack, expected_check  # noqa: F811
) -> None:
    """Each stored identity is attacked separately; every attack must be caught."""
    experiment, variant, plan = experiment_and_variants
    run_id = f"srun-r2-tamper-{attack}"
    if attack == "params_adhoc":
        # An ad-hoc run has no Variant, so the binding trigger does not apply and
        # the readback is the only defence against a silently edited parameter set.
        _insert_run(warehouse_db, strategy_run_id=run_id, plan=plan,
                    experiment_id=None, variant_id=None,
                    params={"period": 5}, params_sha256=plan.sha256()[:64])
    else:
        _insert_run(warehouse_db, strategy_run_id=run_id, plan=plan,
                    experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
                    variant=variant, params=variant.params, params_sha256=variant.params_sha256)

    with psycopg.connect(warehouse_db) as conn:
        if attack == "plan_content":
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET result_summary = jsonb_set("
                "result_summary, '{research_plan,date_scope,warmup_days}', %s::jsonb) "
                "WHERE strategy_run_id = %s", (json.dumps(999), run_id))
        elif attack == "plan_hash":
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET result_summary = jsonb_set("
                "result_summary, '{research_plan_sha256}', %s::jsonb) "
                "WHERE strategy_run_id = %s", (json.dumps("c" * 64), run_id))
        elif attack == "params_adhoc":
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET params = %s WHERE strategy_run_id = %s",
                (Jsonb({"period": 99}), run_id))
        elif attack == "universe_hash":
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET universe = jsonb_set("
                "universe, '{membership_content_hash}', %s::jsonb) WHERE strategy_run_id = %s",
                (json.dumps("d" * 64), run_id))
        elif attack == "dataset_rows":
            conn.execute(
                "DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s "
                "AND ordinal = 1", (run_id,))

    report = verify_strategy_run_identity(warehouse_db, run_id)
    by_name = {check.name: check for check in report.checks}
    assert by_name[expected_check].status == "FAIL", report.report()
    assert not report.verified


def test_variant_binding_attacks_are_refused(
    warehouse_db: str, experiment_and_variants  # noqa: F811
) -> None:
    experiment, variant, plan = experiment_and_variants
    _insert_run(warehouse_db, strategy_run_id="srun-r2-binding", plan=plan,
                experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
                variant=variant, params=variant.params, params_sha256=variant.params_sha256)

    # Attack 1: detach one half of the pair — the storage layer refuses outright.
    with pytest.raises(psycopg.errors.RaiseException) as detached:
        with psycopg.connect(warehouse_db) as conn:
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET variant_id = NULL "
                "WHERE strategy_run_id = 'srun-r2-binding'")
    assert "cannot be attached, detached or rebound" in str(detached.value)

    # Attack 1b: an experiment_id without its variant_id is refused by a storage
    # CHECK constraint, so the pairing cannot be broken by an INSERT either.
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert_run(warehouse_db, strategy_run_id="srun-r2-unpaired", plan=plan,
                    experiment_id=experiment.experiment_id, variant_id=None,
                    params={"period": 5}, params_sha256="0" * 64)

    # The readback's own pairing check stays as the second line of defence for
    # legacy rows written before the constraint existed (covered by the legacy test).

    # Attack 2: re-point the run at another Experiment's Variant.
    other = create_experiment(
        warehouse_db, experiment_key="r2-other", name="Other", research_question="q",
        hypothesis="h", research_scope={"research_plan": json.loads(plan.canonical_json())},
    )
    foreign = create_experiment_variant(
        warehouse_db, experiment_id=other.experiment_id, variant_key="period-5-other",
        name="other period 5", plugin_id="zscore-topn", params=variant.params,
        change_description="foreign variant",
    )
    with pytest.raises(psycopg.errors.RaiseException) as rebound:
        with psycopg.connect(warehouse_db) as conn:
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET experiment_id = %s, variant_id = %s "
                "WHERE strategy_run_id = 'srun-r2-binding'",
                (experiment.experiment_id, foreign.variant_id))
    assert "cannot be attached, detached or rebound" in str(rebound.value)

    # The same mismatch introduced at INSERT time (a foreign Variant bound to the
    # wrong Experiment) must be caught by the readback rather than by the trigger.
    with pytest.raises(psycopg.errors.RaiseException):
        _insert_run(warehouse_db, strategy_run_id="srun-r2-foreign", plan=plan,
                    experiment_id=experiment.experiment_id, variant_id=foreign.variant_id,
                    variant=foreign, params=foreign.params,
                    params_sha256=foreign.params_sha256)


def test_database_refuses_to_rewrite_a_variant_bound_run(
    warehouse_db: str, experiment_and_variants  # noqa: F811
) -> None:
    """Attempt the forbidden writes and observe rejection (Noos §1).

    ``strategy_lab.validate_strategy_run_variant_binding`` is the storage-layer
    guard: parameters, plugin identity and the Experiment/Variant binding of a
    published run cannot be edited after the fact.
    """
    experiment, variant, plan = experiment_and_variants
    _insert_run(warehouse_db, strategy_run_id="srun-r2-immutable", plan=plan,
                experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
                variant=variant, params=variant.params, params_sha256=variant.params_sha256)

    attacks = (
        ("params", "UPDATE strategy_lab.strategy_run SET params = %s WHERE strategy_run_id = %s",
         (Jsonb({**variant.params, "top_n": 99}), "srun-r2-immutable")),
        ("plugin_version",
         "UPDATE strategy_lab.strategy_run SET plugin_version = '9.9.9' WHERE strategy_run_id = %s",
         ("srun-r2-immutable",)),
        ("detach_variant",
         "UPDATE strategy_lab.strategy_run SET variant_id = NULL WHERE strategy_run_id = %s",
         ("srun-r2-immutable",)),
        ("rebind_experiment",
         "UPDATE strategy_lab.strategy_run SET experiment_id = %s WHERE strategy_run_id = %s",
         ("00000000-0000-4000-8000-000000000000", "srun-r2-immutable")),
    )
    for name, sql, args in attacks:
        with pytest.raises(psycopg.errors.RaiseException) as excinfo:
            with psycopg.connect(warehouse_db) as conn:
                conn.execute(sql, args)
        assert "Variant" in str(excinfo.value) or "identity" in str(excinfo.value), (
            f"{name}: unexpected refusal reason {excinfo.value}"
        )

    # The stored row is unchanged after all four refused attacks.
    row = read_strategy_run(warehouse_db, "srun-r2-immutable")
    assert row is not None
    assert row["variant_id"] == variant.variant_id
    assert row["experiment_id"] == experiment.experiment_id
    assert row["plugin_version"] == variant.plugin_version


def test_legacy_run_is_incomplete_and_never_verifies_as_comparable(
    warehouse_db: str, experiment_and_variants  # noqa: F811
) -> None:
    experiment, variant, _plan = experiment_and_variants
    _insert_run(warehouse_db, strategy_run_id="srun-r2-legacy", plan=None,
                experiment_id=None, variant_id=None, completeness=None)
    report = verify_strategy_run_identity(warehouse_db, "srun-r2-legacy")
    by_name = {check.name: check for check in report.checks}
    assert by_name["research_plan_stored"].status == "NOT_RUN"
    assert by_name["identity_completeness_recorded"].status == "FAIL"
    assert not report.verified
    counts = report.counts
    assert counts["skipped"] >= 1 and counts["failed"] >= 1


def test_legacy_experiment_scope_is_never_rewritten(
    warehouse_db: str  # noqa: F811
) -> None:
    legacy_scope = {"window": {"start": "2024-01-02"}, "fixed": ["universe"], "note": "free form"}
    experiment = create_experiment(
        warehouse_db, experiment_key="r2-legacy-scope", name="Legacy", research_question="q",
        hypothesis="h", research_scope=legacy_scope,
    )
    with psycopg.connect(warehouse_db) as conn:
        before = conn.execute(
            "SELECT research_scope FROM strategy_lab.experiment_definition "
            "WHERE experiment_id = %s", (experiment.experiment_id,)).fetchone()[0]

    plan, completeness = resolve_plan(experiment_scope=before)
    assert plan is None
    assert completeness == "INCOMPLETE_LEGACY_RESEARCH_SCOPE"

    with psycopg.connect(warehouse_db) as conn:
        after = conn.execute(
            "SELECT research_scope FROM strategy_lab.experiment_definition "
            "WHERE experiment_id = %s", (experiment.experiment_id,)).fetchone()[0]
    assert after == before, "a legacy scope must be preserved verbatim, not upgraded in place"


def test_one_strategy_run_feeds_both_paths_with_independent_ids(
    warehouse_db: str, experiment_and_variants  # noqa: F811
) -> None:
    """0..N EvaluationRuns and 0..N BacktestRuns per StrategyRun, IDs never mixed."""
    experiment, variant, plan = experiment_and_variants
    _insert_run(warehouse_db, strategy_run_id="srun-r2-paths", plan=plan,
                experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
                variant=variant, params=variant.params, params_sha256=variant.params_sha256)
    now = datetime.now(timezone.utc)
    with psycopg.connect(warehouse_db) as conn:
        for index in range(2):
            conn.execute(
                """
                INSERT INTO backtest.signal_evaluation_run (
                    evaluation_run_id, strategy_run_id, strategy_run_schema_version,
                    strategy_run_content_hash, price_convention, reference_basis, horizons,
                    universe_tag, universe_size, start_date, end_date, signal_count,
                    row_count, replayability, created_at
                ) VALUES (%s, 'srun-r2-paths', 'signal-dataset/1', %s, 'hfq_research',
                          'decision_close', %s, 'universe_dataset[5309]', 5309,
                          '2024-01-02', '2024-06-28', 10, 100, 'LIMITED', %s)
                """,
                (f"eval-r2-{index}", "9" * 64, Jsonb([1, 5, 10, 20]), now),
            )
        conn.execute(
            """
            INSERT INTO backtest.backtest_run (
                backtest_run_id, strategy_run_id, strategy_run_schema_version,
                strategy_run_content_hash, start_date, end_date, initial_cash,
                replayability, created_at
            ) VALUES ('bt-r2-0', 'srun-r2-paths', 'signal-dataset/1', %s,
                      '2024-01-02', '2024-06-28', 1000000, 'LIMITED', %s)
            """,
            ("9" * 64, now),
        )

    paths = evaluation_paths_for_run(warehouse_db, "srun-r2-paths")
    assert set(paths) == {SIGNAL_EVALUATION, PORTFOLIO_BACKTEST}
    with psycopg.connect(warehouse_db) as conn:
        evals = [row[0] for row in conn.execute(
            "SELECT evaluation_run_id FROM backtest.signal_evaluation_run "
            "WHERE strategy_run_id = 'srun-r2-paths' ORDER BY 1").fetchall()]
        backtests = [row[0] for row in conn.execute(
            "SELECT backtest_run_id FROM backtest.backtest_run "
            "WHERE strategy_run_id = 'srun-r2-paths' ORDER BY 1").fetchall()]
    assert evals == ["eval-r2-0", "eval-r2-1"]
    assert backtests == ["bt-r2-0"]
    assert not (set(evals) & set(backtests)), "run identities must not be mixed"


def test_two_real_variants_under_one_shared_plan_compare_as_comparable(
    warehouse_db: str  # noqa: F811
) -> None:
    """The G2 chain, for real: one Experiment, ONE shared plan, TWO Variants.

    Experiment -> common ResearchPlan (identical hash for both arms)
              -> Variant A (period=5) -> StrategyRun A -> EvaluationRun A
              -> Variant B (period=10) -> StrategyRun B -> EvaluationRun B

    Each run is bound to its own Variant, carries that Variant's canonical
    params and params_sha256 (enforced by the storage trigger), stores the SAME
    plan hash, and consumes a feature input whose identity differs. The only
    difference between the arms must be the declared controlled variable.
    """
    shared = _plan(5)  # the Experiment's common plan; the reference period is 5
    scope = {"research_plan": json.loads(shared.canonical_json())}
    experiment = create_experiment(
        warehouse_db,
        experiment_key="r2-two-variant-comparison",
        name="ZScore Period Comparison",
        research_question="Does the z-score lookback period change ranking quality?",
        hypothesis="Period 5 underperforms period 10 net of costs.",
        comparison_dimensions=("period",),
        research_scope=scope,
    )
    base_params = {
        "zscore_type": "close", "entry_threshold": 2.0, "top_n": 10,
        "cooldown_days": 5, "stop_loss_pct": -0.08, "max_positions": 3,
        "hold_days": 5, "verification_window_days": 7,
    }
    variant_a = create_experiment_variant(
        warehouse_db, experiment_id=experiment.experiment_id, variant_key="period-5-real",
        name="period 5", plugin_id="zscore-topn", params={**base_params, "period": 5},
        change_description="controlled variable period=5",
    )
    variant_b = create_experiment_variant(
        warehouse_db, experiment_id=experiment.experiment_id, variant_key="period-10-real",
        name="period 10", plugin_id="zscore-topn", params={**base_params, "period": 10},
        change_description="controlled variable period=10",
    )
    assert variant_a.variant_id != variant_b.variant_id
    assert variant_a.params_sha256 != variant_b.params_sha256
    _insert_universe_dataset(warehouse_db)

    for run_id, variant, feature_hash in (
        ("srun-r2-arm-a", variant_a, FEATURE_HASH_PERIOD_5),
        ("srun-r2-arm-b", variant_b, FEATURE_HASH_PERIOD_10),
    ):
        _insert_run(
            warehouse_db, strategy_run_id=run_id, plan=shared,
            experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
            variant=variant, params=variant.params, params_sha256=variant.params_sha256,
            feature_identity=feature_hash,
        )
        _insert_evaluation(warehouse_db, run_id, f"eval-{run_id}")

    # Both arms resolve the shared plan and its hash from the persisted rows.
    left = run_evidence_from_db(warehouse_db, "srun-r2-arm-a")
    right = run_evidence_from_db(warehouse_db, "srun-r2-arm-b")
    assert left.plan_sha256 == right.plan_sha256 == shared.sha256()
    assert left.variant_params["period"] == 5 and right.variant_params["period"] == 10
    assert left.variant_id != right.variant_id
    assert left.persisted_path_configs == (SIGNAL_EVALUATION,)
    assert left.path_config(SIGNAL_EVALUATION) == right.path_config(SIGNAL_EVALUATION)

    left_report = verify_strategy_run_identity(warehouse_db, "srun-r2-arm-a")
    right_report = verify_strategy_run_identity(warehouse_db, "srun-r2-arm-b")
    assert left_report.verified and right_report.verified, (
        left_report.report(), right_report.report())

    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.COMPARABLE, verdict.report()
    explained = [item for item in verdict.differences if item.controlled and item.allowed]
    assert explained, "the controlled period difference must be reported and explained"

    # The portfolio path has no persisted record for either arm: it must BLOCK
    # rather than borrow the signal-evaluation result.
    portfolio = compare_runs(left, right, path=PORTFOLIO_BACKTEST)
    assert portfolio.status is ComparisonStatus.BLOCKED, portfolio.report()


def test_a_real_path_configuration_difference_refuses_only_that_path(
    warehouse_db: str  # noqa: F811
) -> None:
    """Path identity comes from the persisted rows, not from result_summary."""
    shared = _plan(5)
    experiment = create_experiment(
        warehouse_db, experiment_key="r2-path-config", name="Path config",
        research_question="q", hypothesis="h", comparison_dimensions=("period",),
        research_scope={"research_plan": json.loads(shared.canonical_json())},
    )
    base_params = {
        "zscore_type": "close", "entry_threshold": 2.0, "top_n": 10,
        "cooldown_days": 5, "stop_loss_pct": -0.08, "max_positions": 3,
        "hold_days": 5, "verification_window_days": 7,
    }
    variant_a = create_experiment_variant(
        warehouse_db, experiment_id=experiment.experiment_id, variant_key="cfg-a",
        name="a", plugin_id="zscore-topn", params={**base_params, "period": 5},
        change_description="a",
    )
    variant_b = create_experiment_variant(
        warehouse_db, experiment_id=experiment.experiment_id, variant_key="cfg-b",
        name="b", plugin_id="zscore-topn", params={**base_params, "period": 10},
        change_description="b",
    )
    _insert_universe_dataset(warehouse_db)
    for run_id, variant, feature_hash in (
        ("srun-r2-cfg-a", variant_a, FEATURE_HASH_PERIOD_5),
        ("srun-r2-cfg-b", variant_b, FEATURE_HASH_PERIOD_10),
    ):
        _insert_run(warehouse_db, strategy_run_id=run_id, plan=shared,
                    experiment_id=experiment.experiment_id, variant_id=variant.variant_id,
                    variant=variant, params=variant.params,
                    params_sha256=variant.params_sha256, feature_identity=feature_hash)
    _insert_evaluation(warehouse_db, "srun-r2-cfg-a", "eval-cfg-a", horizons=[1, 5, 10, 20])
    # The second arm is evaluated with a DIFFERENT horizon set: a real,
    # persisted configuration difference on the signal-evaluation path.
    _insert_evaluation(warehouse_db, "srun-r2-cfg-b", "eval-cfg-b", horizons=[1, 5, 10])

    left = run_evidence_from_db(warehouse_db, "srun-r2-cfg-a")
    right = run_evidence_from_db(warehouse_db, "srun-r2-cfg-b")
    assert left.path_config(SIGNAL_EVALUATION) != right.path_config(SIGNAL_EVALUATION)
    verdict = compare_runs(left, right, path=SIGNAL_EVALUATION)
    assert verdict.status is ComparisonStatus.NOT_COMPARABLE, verdict.report()
    assert any(item.field_path == f"evaluation.{SIGNAL_EVALUATION}.config_sha256"
               and not item.allowed for item in verdict.differences), verdict.report()
