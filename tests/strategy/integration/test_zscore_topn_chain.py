"""Cross-repo acceptance for a feature-input, cross-sectional, stateful thesis.

Same discipline as the SMA chain — a disposable database built from the real
migration chains, deterministic fixtures, a real Plugin Artifact — but this one
exercises what a market-only chain cannot:

    indicators.listing_zscore (real table, created by Indicators' own Alembic)
      -> Strategy Feature Reader (read-only, decision-day slices)
      -> ZScore Top-N Cooldown thesis (ranking, top-N, 21-trading-day cooldown)
      -> immutable Signal Dataset with market AND feature fingerprints
      -> Backtest PgSignalDatasetReader Preflight (schema / rows / hash)
      -> Portfolio Backtest under an explicit ``hold-to-end`` exit policy

The expected dataset is written down in ``ci_feature_fixtures`` BEFORE the run:
an explicit ranked target snapshot on every decision day, with only four ENTRY /
EXIT change events. A test that only asserted "some signals appeared" would pass
for the wrong reasons.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import psycopg
import pytest
from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.tasks.run_portfolio_backtest import (
    AllocationSpecError,
    ExitPolicyError,
    run_portfolio_backtest,
)

from nooshare_core.strategy.contract.artifact import build_plugin_artifact, repo_commit
from nooshare_core.strategy.experiments.persistence import (
    create_experiment,
    create_experiment_variant,
)
from nooshare_core.strategy.infrastructure.feature_reader import FeatureReader, FeatureRequest
from nooshare_core.strategy.infrastructure.lab_persistence import StrategyRunConflictError
from nooshare_core.strategy.infrastructure.universe_dataset_writer import (
    persist_universe_dataset,
    prepare_dataset,
)
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunPreflightError,
    SignalRunRequest,
    generate_signal_run,
)
from nooshare_core.strategy.theses import catalog
from nooshare_core.strategy.theses.zscore_topn.params import ZScoreTopNParams
from nooshare_core.strategy.universes import catalog as universe_catalog
from nooshare_core.strategy.universes.dataset import (
    UniverseDataset,
    membership_content_hash,
)
from nooshare_core.strategy.universes.membership import MembershipInterval
from tests.strategy.integration import ci_feature_fixtures as features
from tests.strategy.integration import ci_market_fixtures as market
from tests.strategy.integration.conftest import REQUIRE_DB

TOPN = catalog.resolve("zscore-topn")
INITIAL_CASH = Decimal(1000000)
UNIVERSE = Universe.of([str(listing) for listing in features.LISTINGS])
START, END = market.TRADING_DAYS[0], market.TRADING_DAYS[-1]
COMMIT = "c" * 40
PARAMS = {
    "zscore_type": "close",
    "period": features.PERIOD,
    "entry_threshold": features.ENTRY_THRESHOLD,
    "top_n": features.TOP_N,
    "cooldown_days": features.COOLDOWN_DAYS,
    "stop_loss_pct": None,
    # Phase 9-11 parameters, stated explicitly: the fixture's expected dataset
    # assumes the first qualifying observation can be selected and that a member
    # leaving the target exits on that day, so the confirmation window and the
    # holding period are set to their minimum and the position cap equals top_n.
    "max_positions": features.TOP_N,
    "hold_days": 1,
    "verification_window_days": 1,
}


@pytest.fixture(scope="module")
def feature_db(warehouse_indicators_db: str) -> str:
    """Market slice + the hand-designed feature slice, on a disposable database."""
    with psycopg.connect(warehouse_indicators_db) as conn:
        market.install(conn)
        features.install(conn)
    return warehouse_indicators_db


def _request(db_url: str, run_id: str, artifact=None, **overrides) -> SignalRunRequest:
    kwargs: dict = {
        "thesis_id": TOPN.plugin_id,
        "universe": UNIVERSE,
        "start_date": START,
        "end_date": END,
        "db_url": db_url,
        "params": PARAMS,
        "strategy_run_id": run_id,
        "exit_policy": "hold-to-end",
        "st_policy": "st-policy-v2:include-control",
        "artifact": artifact,
    }
    kwargs.update(overrides)
    return SignalRunRequest(**kwargs)


def _persist_feature_dataset(db_url: str) -> UniverseDataset:
    """Persist one immutable dataset covering all feature-fixture listings."""
    end_exclusive = END + timedelta(days=1)
    dataset = UniverseDataset(
        dataset_id=str(uuid.uuid4()),
        definition=universe_catalog.A_SHARE_COMMON_STOCKS,
        start_date=START,
        end_date=END,
        intervals=(
            MembershipInterval(
                listing_id=str(listing_id),
                valid_from=START,
                valid_to_exclusive=end_exclusive,
            )
            for listing_id in features.LISTINGS
        ),
        source_fingerprints=(
            {
                "kind": "listing_source",
                "source_product": "market.listing",
                "fields": ["listing_id", "list_date", "delist_date"],
                "predicate": "fixture membership",
                "requested_start": START.isoformat(),
                "requested_end": END.isoformat(),
                "row_count": len(features.LISTINGS),
                "content_hash": "f" * 64,
                "read_at": "2026-01-01T00:00:00+00:00",
            },
        ),
        strategy_repo_commit_hash=COMMIT,
    )
    persist_universe_dataset(
        db_url,
        prepare_dataset(
            dataset,
            builder_semantics_version="1",
            exclusion_summary={},
        ),
    )
    return dataset


@pytest.fixture(scope="module")
def published_run(feature_db: str, tmp_path_factory):
    """One real VERIFIED StrategyRun over the fixture features."""
    artifact = build_plugin_artifact(
        TOPN.plugin_id,
        TOPN.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("ci-feature-artifacts"),
        require_clean_tree=False,
    )
    _, tree_clean = repo_commit()
    if REQUIRE_DB and not tree_clean:
        pytest.fail("CI must build artifacts from a clean checkout")

    run_id = f"srun-ci-topn-{uuid.uuid4().hex[:10]}"
    result = generate_signal_run(_request(feature_db, run_id, artifact))
    return feature_db, run_id, artifact, result


def test_the_published_dataset_is_exactly_the_expected_selection(published_run) -> None:
    db_url, run_id, _, result = published_run

    with psycopg.connect(db_url) as conn:
        rows = conn.execute(
            "SELECT ordinal, listing_id, signal_date, signal_type, score, reason "
            "FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s ORDER BY ordinal",
            (run_id,),
        ).fetchall()
        selections = conn.execute(
            "SELECT signal_date, listing_id, rank, score "
            "FROM strategy_lab.signal_selection WHERE strategy_run_id = %s "
            "ORDER BY signal_date, rank",
            (run_id,),
        ).fetchall()
        decision_days = conn.execute(
            "SELECT signal_date FROM strategy_lab.signal_selection_day "
            "WHERE strategy_run_id = %s ORDER BY signal_date",
            (run_id,),
        ).fetchall()

    assert len(rows) == len(features.EXPECTED_SIGNALS) == 4
    for ordinal, (row, expected) in enumerate(zip(rows, features.EXPECTED_SIGNALS, strict=True)):
        listing_id, day, action, score, rank = expected
        assert row[0] == ordinal
        assert row[1] == listing_id
        assert row[2] == day
        assert row[3] == action
        if action == "ENTRY":
            assert Decimal(row[4]) == Decimal(str(score))
            assert row[5] == (
                f"zscore_topn:rank={rank}:close_zscore_{features.PERIOD}"
                f">{features.ENTRY_THRESHOLD}"
            )
        else:
            assert row[4] is None
            assert row[5] == "zscore_topn:dropped_from_target"

    assert result.row_count == 4
    assert result.entry_count == 3 and result.exit_count == 1
    assert result.decision_day_count == features.DECISION_DAY_COUNT
    assert result.selection_row_count == features.EXPECTED_SELECTION_ROW_COUNT

    # Every decision day is explicit, including the suspended day, and the
    # target is a ranked snapshot rather than an event log.
    assert [row[0] for row in decision_days] == market.TRADING_DAYS
    assert len(selections) == features.EXPECTED_SELECTION_ROW_COUNT
    assert {row[1] for row in selections} == {features.LISTING_1, features.LISTING_2}
    for day in market.TRADING_DAYS:
        day_rows = [row for row in selections if row[0] == day]
        assert [row[2] for row in day_rows] == list(range(1, len(day_rows) + 1))
        assert {row[1] for row in day_rows} == (
            {features.LISTING_1}
            if day == features.SELECT_DAY_3
            else {features.LISTING_1, features.LISTING_2}
        )

    # Retained members appear in the snapshot without a repeated ENTRY event.
    assert [
        (row[1], row[2]) for row in selections if row[0] == features.SELECT_DAY_2
    ] == [(features.LISTING_1, 1), (features.LISTING_2, 2)]
    assert not any(
        row[2] == features.SELECT_DAY_2 for row in rows
    ), "a retained member must not emit a second ENTRY"


def test_the_run_records_both_input_fingerprints(published_run) -> None:
    db_url, run_id, artifact, result = published_run

    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            "SELECT plugin_id, plugin_version, contract_version, identity_verification, "
            "strategy_repo_commit_hash, plugin_artifact_sha256, params, param_schema_version, "
            "universe, input_fingerprints, signal_dataset_content_hash, "
            "signal_dataset_row_count, signal_dataset_ordering, result_summary, "
            "backtest_runtime_version, status "
            "FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (run_id,),
        ).fetchone()

    assert row[0] == TOPN.plugin_id and row[1] == TOPN.plugin_version
    assert row[2] == PLUGIN_CONTRACT_VERSION
    # A clean checkout publishes VERIFIED; a dirty one must stay UNVERIFIED.
    # Under BACKTEST_REQUIRE_DB=1 (CI) the fixture already fails on a dirty tree,
    # so the CI assertion is the strict one.
    _, tree_clean = repo_commit()
    assert row[3] == ("VERIFIED" if tree_clean else "UNVERIFIED")
    assert row[4] == artifact.strategy_repo_commit_hash
    assert row[5] == artifact.sha256 and len(row[5]) == 64
    # The stored snapshot is the complete canonical schema v3 parameter set of
    # the request — compared against the thesis' own canonical form, never
    # against a partial hand-written subset.
    assert row[6] == ZScoreTopNParams(**PARAMS).canonical() == PARAMS
    assert row[7] == ZScoreTopNParams.schema_version == "3"

    universe = row[8]
    assert universe["listing_ids"] == list(UNIVERSE.listing_ids)
    assert universe["content_hash"] == UNIVERSE.content_hash()
    assert universe["tag"] == UNIVERSE.tag()

    fingerprints = {fp["kind"]: fp for fp in row[9]}
    assert set(fingerprints) == {"market", "feature"}
    assert fingerprints["market"]["source_product"] == "market.daily_bar_hfq"
    assert fingerprints["market"]["row_count"] == features.MARKET_ROW_COUNT
    assert fingerprints["feature"]["source_product"] == "indicators.listing_zscore"
    assert fingerprints["feature"]["row_count"] == features.FEATURE_ROW_COUNT
    assert fingerprints["feature"]["date_range"] == [
        market.BAR_DAYS[0].isoformat(),
        market.BAR_DAYS[-1].isoformat(),
    ]

    assert row[10] == result.content_hash
    assert row[11] == 4
    assert row[12] == "signal_date,listing_id,action"
    assert row[13]["exit_policy"] == "hold-to-end"
    assert row[13]["warmup_days"] == 0
    assert len(row[13]["params_sha256"]) == 64
    assert row[14] is not None  # Backtest runtime version recorded
    assert row[15] == "COMPLETED"


def test_a_reentry_waits_out_the_cooldown(published_run) -> None:
    """A name outside the target must be at least cooldown+1 trading days from entry.

    Retained members do not re-enter at all; only a real target departure and
    later ENTRY are checked. Counted on the official calendar, not on bars.
    """
    db_url, run_id, _, _ = published_run
    with psycopg.connect(db_url) as conn:
        gaps = conn.execute(
            """
            WITH sig AS (
                SELECT listing_id, signal_date,
                       lag(signal_date) OVER (
                           PARTITION BY listing_id ORDER BY signal_date
                       ) AS prev_date
                FROM strategy_lab.signal_dataset
                WHERE strategy_run_id = %s AND signal_type = 'ENTRY'
            )
            SELECT listing_id, prev_date, signal_date,
                   (SELECT count(*) FROM market.trading_calendar c
                     WHERE c.is_trading_day
                       AND c.trade_date > sig.prev_date
                       AND c.trade_date <= sig.signal_date) AS gap
            FROM sig WHERE prev_date IS NOT NULL
            """,
            (run_id,),
        ).fetchall()

    # Only L2 re-enters after leaving the target; L1 is retained throughout.
    assert len(gaps) == 1
    listing_id, prev_date, signal_date, gap = gaps[0]
    assert listing_id == features.LISTING_2
    assert (prev_date, signal_date) == (features.SELECT_DAY_1, features.SELECT_DAY_4)
    assert gap >= features.COOLDOWN_DAYS + 1

    with psycopg.connect(db_url) as conn:
        membership = conn.execute(
            "SELECT l.listing_id, l.signal_date "
            "FROM strategy_lab.signal_selection l "
            "WHERE l.strategy_run_id = %s AND l.listing_id = %s "
            "AND l.signal_date IN (%s, %s, %s) "
            "ORDER BY l.signal_date",
            (
                run_id,
                features.LISTING_2,
                features.SELECT_DAY_2,
                features.SELECT_DAY_3,
                features.SELECT_DAY_4,
            ),
        ).fetchall()
    # Retained before the data gap, absent on the gap day, re-entered after it.
    assert [row[1] for row in membership] == [
        features.SELECT_DAY_2,
        features.SELECT_DAY_4,
    ]


def test_backtest_preflight_accepts_the_dataset(published_run) -> None:
    db_url, run_id, _, result = published_run
    reader = PgSignalDatasetReader(db_url)
    ref = reader.read_strategy_run_ref(run_id)
    dataset = reader.read(run_id)  # raises PreflightError on any mismatch

    assert ref.content_hash == result.content_hash
    assert dataset.content_hash() == result.content_hash
    assert dataset.row_count == 4
    assert dataset.schema_version == "p0.v2"
    assert dataset.date_range() == (START, END)
    assert len(dataset.decision_days) == features.DECISION_DAY_COUNT
    assert dataset.selection_row_count == features.EXPECTED_SELECTION_ROW_COUNT
    assert [
        row.listing_id for row in dataset.selection_on(features.SELECT_DAY_3)
    ] == [str(features.LISTING_1)]
    assert dataset.is_decision_day(market.NO_BAR_DAY)


def test_a_selection_dataset_is_equal_weighted_without_an_exit_policy(
    published_run,
) -> None:
    db_url, run_id, _, result = published_run
    backtest_run_id = f"bt-ci-topn-{uuid.uuid4().hex[:10]}"

    outcome = run_portfolio_backtest(
        db_url,
        run_id,
        backtest_run_id=backtest_run_id,
        initial_cash=INITIAL_CASH,
    )

    assert outcome.publication == "published"
    assert outcome.validation_passed is True, outcome.failed_checks
    assert outcome.dataset_content_hash == result.content_hash
    assert outcome.counts.fills >= 1
    assert outcome.manifest.execution_semantics["decision_model"] == "selection_snapshot"
    assert outcome.manifest.execution_semantics["allocation_policy"] == "equal_weight"

    with psycopg.connect(db_url) as conn:
        stored = conn.execute(
            "SELECT strategy_run_id, strategy_run_schema_version, strategy_run_content_hash "
            "FROM backtest.backtest_run WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()
    assert stored == (run_id, "p0.v2", result.content_hash)


def test_a_selection_dataset_refuses_entry_sizing_allocation(published_run) -> None:
    """A fixed-shares request would be ignored; refuse it instead."""
    db_url, run_id, _, _ = published_run
    with pytest.raises(AllocationSpecError, match="equal-weighted"):
        run_portfolio_backtest(
            db_url,
            run_id,
            backtest_run_id=f"bt-ci-topn-{uuid.uuid4().hex[:10]}",
            initial_cash=INITIAL_CASH,
            allocation="fixed-shares:100",
        )


def test_an_unknown_exit_policy_is_refused(published_run) -> None:
    db_url, run_id, _, _ = published_run
    with pytest.raises(ExitPolicyError, match="unknown exit policy"):
        run_portfolio_backtest(
            db_url,
            run_id,
            backtest_run_id=f"bt-ci-topn-{uuid.uuid4().hex[:10]}",
            initial_cash=INITIAL_CASH,
            exit_policy="invented",
        )


def test_republishing_the_run_id_is_refused(published_run) -> None:
    db_url, run_id, artifact, _ = published_run
    with pytest.raises(StrategyRunConflictError, match="immutable"):
        generate_signal_run(_request(db_url, run_id, artifact))

    with psycopg.connect(db_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
                (run_id,),
            ).fetchone()[0]
            == 1
        )


def test_an_unpublished_feature_period_is_refused_at_preflight(published_run) -> None:
    """The fixture publishes period 20 only; asking for 60 must fail, not run empty."""
    db_url, _, artifact, _ = published_run
    with pytest.raises(SignalRunPreflightError, match="no close_zscore rows"):
        generate_signal_run(
            _request(
                db_url,
                f"srun-ci-topn-{uuid.uuid4().hex[:10]}",
                artifact,
                params={**PARAMS, "period": 60},
            )
        )

    with psycopg.connect(db_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM strategy_lab.strategy_run WHERE params->>'period' = '60'"
            ).fetchone()[0]
            == 0
        )




def test_st_research_policy_excludes_only_the_st_listing_on_signal_day(
    feature_db: str, tmp_path_factory
) -> None:
    """Real market.listing_risk_status facts drive the Strategy policy layer.

    Both arms use the same UniverseDataset; only the explicit versioned ST
    policy differs (exclude on signal date vs include control).
    """
    from nooshare_core.strategy.experiments.research_policy import (
        ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
        ST_POLICY_ID_INCLUDE_CONTROL,
    )

    artifact = build_plugin_artifact(
        TOPN.plugin_id,
        TOPN.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("ci-st-policy-artifacts"),
        require_clean_tree=False,
    )
    dataset = _persist_feature_dataset(feature_db)

    include = generate_signal_run(
        _request(
            feature_db,
            f"srun-ci-st-include-{uuid.uuid4().hex[:8]}",
            artifact,
            params={},
            universe=None,
            universe_dataset_id=dataset.dataset_id,
            st_policy=ST_POLICY_ID_INCLUDE_CONTROL,
        )
    )
    # The policy is evaluated on the signal date: pick a day the include arm
    # actually publishes (the first decision day can sit inside the warm-up
    # window after the fixture contract alignment), then mark LISTING_1 as ST
    # on exactly that day and re-run with the exclude policy.
    with psycopg.connect(feature_db) as conn:
        include_day1 = {
            str(row[0])
            for row in conn.execute(
                "SELECT listing_id FROM strategy_lab.signal_selection "
                "WHERE strategy_run_id = %s AND signal_date = ("
                "  SELECT min(signal_date) FROM strategy_lab.signal_selection"
                "  WHERE strategy_run_id = %s)",
                (include.strategy_run_id, include.strategy_run_id),
            ).fetchall()
        }
        assert include_day1, "the include arm must publish at least one selection day"
        if str(features.LISTING_1) not in include_day1:
            raise AssertionError("fixture assumption broken: LISTING_1 not selected on day 1")
        st_day = conn.execute(
            "SELECT min(signal_date) FROM strategy_lab.signal_selection "
            "WHERE strategy_run_id = %s", (include.strategy_run_id,),
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO market.listing_risk_status (
                listing_id, asset_class, effective_from, effective_to, risk_status_code
            ) VALUES (%s, 'stock', %s, %s, 'ST')
            ON CONFLICT (listing_id, effective_from) DO NOTHING
            """,
            (features.LISTING_1, st_day, st_day),
        )
        conn.commit()

    exclude = generate_signal_run(
        _request(
            feature_db,
            f"srun-ci-st-exclude-{uuid.uuid4().hex[:8]}",
            artifact,
            params={},
            universe=None,
            universe_dataset_id=dataset.dataset_id,
            st_policy=ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
        )
    )

    with psycopg.connect(feature_db) as conn:
        exclude_day1 = {
            str(row[0])
            for row in conn.execute(
                "SELECT listing_id FROM strategy_lab.signal_selection "
                "WHERE strategy_run_id = %s AND signal_date = %s",
                (exclude.strategy_run_id, st_day),
            ).fetchall()
        }
        include_day1 = {
            str(row[0])
            for row in conn.execute(
                "SELECT listing_id FROM strategy_lab.signal_selection "
                "WHERE strategy_run_id = %s AND signal_date = %s",
                (include.strategy_run_id, st_day),
            ).fetchall()
        }
    assert str(features.LISTING_1) not in exclude_day1
    assert str(features.LISTING_1) in include_day1
    assert str(features.LISTING_2) in exclude_day1
    assert str(features.LISTING_2) in include_day1
    assert exclude.plan.universe_dataset_id == include.plan.universe_dataset_id
    assert exclude.plan.research_policy["policy"]["policy_id"] == (
        ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE
    )
    assert include.plan.research_policy["policy"]["policy_id"] == (
        ST_POLICY_ID_INCLUDE_CONTROL
    )
    assert [fp["kind"] for fp in exclude.input_fingerprints] == [
        "market",
        "feature",
        "risk_status_facts",
    ]
    assert [fp["kind"] for fp in include.input_fingerprints] == ["market", "feature"]


def test_the_feature_reader_never_exposes_a_later_day(feature_db: str) -> None:
    """Read the real table through the production reader and check the slices."""
    request = FeatureRequest(
        product="indicators.listing_zscore",
        column="close_zscore",
        listing_ids=UNIVERSE.listing_ids,
        start_date=START,
        end_date=END,
        period=features.PERIOD,
    )
    series = FeatureReader(feature_db).read(request)

    assert series.row_count == features.FEATURE_ROW_COUNT
    day = series.slice(features.SELECT_DAY_1)
    assert day.trade_date == features.SELECT_DAY_1
    assert day.value(str(features.LISTING_1), "close_zscore") == 3.0
    assert day.value(str(features.LISTING_3), "close_zscore") == 1.0

    # the day L2's value is missing: absent, not zero, not carried forward
    missing_day = series.slice(features.SELECT_DAY_3)
    assert missing_day.value(str(features.LISTING_2), "close_zscore") is None
    assert missing_day.value(str(features.LISTING_1), "close_zscore") == 3.0

    # every row is inside the requested window and belongs to the universe
    allowed = set(UNIVERSE.listing_ids)
    for listing_id, trade_date, _ in series.rows:
        assert listing_id in allowed
        assert START <= trade_date <= END


def test_variant_bound_run_uses_the_immutable_variant_snapshot(
    feature_db: str, tmp_path_factory
) -> None:
    """The formal Variant is the source of truth for Plugin and parameter identity."""
    artifact = build_plugin_artifact(
        TOPN.plugin_id,
        TOPN.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("ci-variant-topn-artifacts"),
        require_clean_tree=False,
    )
    experiment = create_experiment(
        feature_db,
        experiment_key=f"ci-topn-{uuid.uuid4().hex[:12]}",
        name="CI ZScore Top-N variant binding",
        research_question="Does the Variant snapshot bind a generated StrategyRun?",
        hypothesis="A Variant-bound StrategyRun preserves its exact Plugin and parameter identity.",
        comparison_dimensions=("plugin_id", "params"),
        research_scope={"fixture": "synthetic-ci", "purpose": "contract-validation"},
        created_source="strategy-integration-test",
    )
    variant = create_experiment_variant(
        feature_db,
        experiment_id=experiment.experiment_id,
        variant_key="topn-baseline",
        name="Top-N fixture baseline",
        plugin_id=TOPN.plugin_id,
        params=PARAMS,
        change_description="Baseline parameters for the deterministic feature fixture.",
    )

    dataset = _persist_feature_dataset(feature_db)

    run_id = f"srun-ci-topn-variant-{uuid.uuid4().hex[:10]}"
    request = _request(
        feature_db,
        run_id,
        artifact,
        params={},
        variant_id=variant.variant_id,
        universe=None,
        universe_dataset_id=dataset.dataset_id,
    )
    result = generate_signal_run(request)

    assert result.plan.experiment_id == experiment.experiment_id
    assert result.plan.variant_id == variant.variant_id
    assert result.plan.universe_dataset_id == dataset.dataset_id
    assert result.plan.universe_content_hash == dataset.membership_content_hash()
    assert result.plan.params == variant.params
    assert result.plan.params_sha256 == variant.params_sha256
    assert result.to_dict()["experiment_id"] == experiment.experiment_id
    assert result.to_dict()["variant_id"] == variant.variant_id

    with psycopg.connect(feature_db) as conn:
        row = conn.execute(
            "SELECT experiment_id, variant_id, plugin_id, plugin_version, "
            "param_schema_version, params, result_summary->>'params_sha256', "
            "signal_dataset_content_hash, universe_dataset_id "
            "FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = %s",
            (run_id,),
        ).fetchone()
    assert row == (
        experiment.experiment_id,
        variant.variant_id,
        variant.plugin_id,
        variant.plugin_version,
        variant.param_schema_version,
        variant.params,
        variant.params_sha256,
        result.content_hash,
        uuid.UUID(dataset.dataset_id),
    )


def test_variants_in_one_experiment_share_the_same_universe_dataset(
    feature_db: str, tmp_path_factory
) -> None:
    """One Experiment, two Variants, one immutable Dataset identity and content hash."""
    artifact = build_plugin_artifact(
        TOPN.plugin_id,
        TOPN.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("ci-shared-dataset-artifacts"),
        require_clean_tree=False,
    )
    experiment = create_experiment(
        feature_db,
        experiment_key=f"ci-shared-dataset-{uuid.uuid4().hex[:12]}",
        name="CI shared dataset across Variants",
        research_question="Do Variants in one Experiment share the same frozen Dataset?",
        hypothesis="Both Variant-bound runs retain identical dataset identity and membership hash.",
        comparison_dimensions=("top_n",),
        research_scope={"fixture": "synthetic-ci", "purpose": "shared-dataset-audit"},
        created_source="strategy-integration-test",
    )
    variant_a = create_experiment_variant(
        feature_db,
        experiment_id=experiment.experiment_id,
        variant_key="topn-2",
        name="Top-N 2",
        plugin_id=TOPN.plugin_id,
        params=PARAMS,
        change_description="Baseline top_n=2 on the shared dataset.",
    )
    variant_b = create_experiment_variant(
        feature_db,
        experiment_id=experiment.experiment_id,
        variant_key="topn-1",
        name="Top-N 1",
        plugin_id=TOPN.plugin_id,
        params={**PARAMS, "top_n": 1},
        change_description="Only top_n changes from 2 to 1.",
    )
    dataset = _persist_feature_dataset(feature_db)
    expected_hash = dataset.membership_content_hash()
    assert expected_hash == membership_content_hash(dataset.intervals)

    results = {}
    for variant in (variant_a, variant_b):
        run_id = f"srun-ci-shared-{uuid.uuid4().hex[:10]}"
        results[variant.variant_id] = generate_signal_run(
            _request(
                feature_db,
                run_id,
                artifact,
                params={},
                variant_id=variant.variant_id,
                universe=None,
                universe_dataset_id=dataset.dataset_id,
            )
        )

    assert {result.plan.experiment_id for result in results.values()} == {
        experiment.experiment_id
    }
    assert {result.plan.universe_dataset_id for result in results.values()} == {
        dataset.dataset_id
    }
    assert {result.plan.universe_content_hash for result in results.values()} == {
        expected_hash
    }

    with psycopg.connect(feature_db) as conn:
        rows = conn.execute(
            "SELECT strategy_run_id, experiment_id, variant_id, universe_dataset_id, "
            "universe->>'membership_content_hash', universe->>'definition_id', "
            "universe->>'definition_version', status "
            "FROM strategy_lab.strategy_run WHERE strategy_run_id = ANY(%s) "
            "ORDER BY variant_id",
            ([result.strategy_run_id for result in results.values()],),
        ).fetchall()

    assert len(rows) == 2
    assert {row[1] for row in rows} == {experiment.experiment_id}
    assert {row[2] for row in rows} == {variant_a.variant_id, variant_b.variant_id}
    assert {row[3] for row in rows} == {uuid.UUID(dataset.dataset_id)}
    assert {row[4] for row in rows} == {expected_hash}
    assert {row[5] for row in rows} == {"a-share-common-stocks"}
    assert {row[6] for row in rows} == {"1"}
    assert {row[7] for row in rows} == {"COMPLETED"}


def test_variant_parameter_override_is_refused_before_market_session(
    feature_db: str,
) -> None:
    """A Variant owns params; attempts to override must stop during Preflight."""
    experiment = create_experiment(
        feature_db,
        experiment_key=f"ci-topn-override-{uuid.uuid4().hex[:12]}",
        name="CI ZScore Top-N override rejection",
        research_question="Can CLI values mutate a published Variant?",
        hypothesis="Parameter overrides are rejected before any session or write.",
        created_source="strategy-integration-test",
    )
    variant = create_experiment_variant(
        feature_db,
        experiment_id=experiment.experiment_id,
        variant_key="fixed",
        name="Fixed snapshot",
        plugin_id=TOPN.plugin_id,
        params=PARAMS,
        change_description="The only parameter source is this immutable Variant.",
    )
    run_id = f"srun-ci-topn-override-{uuid.uuid4().hex[:10]}"

    with pytest.raises(SignalRunPreflightError, match="overrides are not allowed"):
        generate_signal_run(
            _request(
                feature_db,
                run_id,
                params=PARAMS,
                variant_id=variant.variant_id,
            )
        )

    with psycopg.connect(feature_db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (run_id,),
        ).fetchone()[0] == 0


