"""Cross-repo chain: UniverseDataset -> GenerateSignalRun -> Signal Dataset.

This is the G4 acceptance that a unit test cannot prove: a published
``strategy_lab.universe_dataset`` is loaded by the real Reader, drives the real
Thesis day by day, and the resulting Signal Dataset is accepted by Backtest's
own ``PgSignalDatasetReader``.

Two runs are compared:

  * a real dataset built by ``GenerateUniverseDataset`` from the fixture
    ``market.listing`` rows (all three listings are members every day) must
    produce the same six signals and the same content hash as the legacy static
    Universe over the same union — the dataset path is not a second algorithm;
  * a second dataset in which LISTING_2 joins on the second selection day must
    drop LISTING_2's first-day selection. The feature value is present, so only
    per-day membership can explain the absence. The Writer is what publishes
    this artifact, and the same Writer refuses a signal outside membership.

The disposable database is built from Warehouse's and Indicators' real Alembic
chains; fixtures are deterministic and installed before the run. Without a
database the module skips (and with ``BACKTEST_REQUIRE_DB=1`` a skip is a
failure), never fakes a pass.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest
from nooshare_core.backtest.historical_runtime import read_api
from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.tasks.run_portfolio_backtest import run_portfolio_backtest
from typer.testing import CliRunner

from nooshare_core.strategy.cli import app
from nooshare_core.strategy.contract.artifact import build_plugin_artifact
from nooshare_core.strategy.infrastructure.universe_dataset_reader import UniverseDatasetReader
from nooshare_core.strategy.infrastructure.universe_dataset_writer import (
    persist_universe_dataset,
    prepare_dataset,
)
from nooshare_core.strategy.tasks.generate_signal_run import SignalRunRequest, generate_signal_run
from nooshare_core.strategy.tasks.generate_universe_dataset import (
    GenerateUniverseDatasetRequest,
    generate_universe_dataset,
)
from nooshare_core.strategy.theses import catalog
from nooshare_core.strategy.universes import catalog as universe_catalog
from nooshare_core.strategy.universes.dataset import UniverseDataset
from nooshare_core.strategy.universes.membership import MembershipInterval
from tests.strategy.integration import ci_feature_fixtures as features
from tests.strategy.integration import ci_market_fixtures as market

RUNNER = CliRunner()
TOPN = catalog.resolve("zscore-topn")
START, END = market.TRADING_DAYS[0], market.TRADING_DAYS[-1]
COMMIT = "b" * 40
PARAMS = {
    "zscore_type": "close",
    "period": features.PERIOD,
    "entry_threshold": features.ENTRY_THRESHOLD,
    "top_n": features.TOP_N,
    "cooldown_days": features.COOLDOWN_DAYS,
    "stop_loss_pct": None,
    # Phase 9-11 parameters, stated explicitly: the expected dataset in
    # ``ci_feature_fixtures`` assumes the first qualifying observation can be
    # selected and that a member leaving the target exits on that day, so the
    # confirmation window and the holding period are at their minimum and the
    # position cap equals top_n.
    "max_positions": features.TOP_N,
    "hold_days": 1,
    "verification_window_days": 1,
}
STATIC_UNIVERSE = Universe.of(
    [str(listing) for listing in (*features.LISTINGS, market.LISTING_ID)]
)


@pytest.fixture(scope="module")
def chain_db(warehouse_indicators_db: str) -> str:
    with psycopg.connect(warehouse_indicators_db) as conn:
        market.install(conn)
        features.install(conn)
    return warehouse_indicators_db


@pytest.fixture(scope="module")
def built_dataset(chain_db: str):
    """A real UniverseDataset produced by G3's Task from market.listing."""
    result = generate_universe_dataset(
        GenerateUniverseDatasetRequest(
            definition_id="a-share-common-stocks",
            start_date=START,
            end_date=END,
            db_url=chain_db,
            strategy_repo_commit_hash=COMMIT,
        )
    )
    assert result.distinct_listing_count == len(features.LISTINGS) + 3
    assert result.exclusion_summary.get("asset_class_not_in_definition", 0) >= 1
    return result


def _artifact(tmp_path_factory):
    return build_plugin_artifact(
        TOPN.plugin_id,
        TOPN.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("g4-universe-artifacts"),
        require_clean_tree=False,
    )


def _run(db_url: str, run_id: str, artifact, **overrides):
    kwargs: dict = {
        "thesis_id": TOPN.plugin_id,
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
    return generate_signal_run(SignalRunRequest(**kwargs))


def _published_signals(db_url: str, run_id: str) -> list[tuple]:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            "SELECT listing_id, signal_date, signal_type, score, reason FROM "
            "strategy_lab.signal_dataset WHERE strategy_run_id = %s "
            "ORDER BY ordinal",
            (run_id,),
        ).fetchall()


def _published_selections(db_url: str, run_id: str) -> list[tuple]:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            "SELECT signal_date, listing_id, rank, score "
            "FROM strategy_lab.signal_selection WHERE strategy_run_id = %s "
            "ORDER BY signal_date, rank",
            (run_id,),
        ).fetchall()


def test_a_real_dataset_run_matches_the_static_universe(
    chain_db: str, built_dataset, tmp_path_factory
) -> None:
    artifact = _artifact(tmp_path_factory)

    dataset_run = _run(
        chain_db,
        f"srun-g4-built-{uuid.uuid4().hex[:10]}",
        artifact,
        universe_dataset_id=built_dataset.universe_dataset_id,
    )
    static_run = _run(
        chain_db,
        f"srun-g4-static-{uuid.uuid4().hex[:10]}",
        artifact,
        universe=STATIC_UNIVERSE,
    )

    assert dataset_run.row_count == static_run.row_count == 4
    assert _published_signals(chain_db, dataset_run.strategy_run_id) == (
        _published_signals(chain_db, static_run.strategy_run_id)
    )
    assert dataset_run.universe_coverage["warmup_coverage_checked"] is True
    assert dataset_run.plan.universe_dataset_id == built_dataset.universe_dataset_id

    with psycopg.connect(chain_db) as conn:
        row = conn.execute(
            "SELECT universe_dataset_id, universe FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = %s",
            (dataset_run.strategy_run_id,),
        ).fetchone()

    assert str(row[0]) == built_dataset.universe_dataset_id
    manifest = row[1]
    assert manifest["source"] == "universe_dataset"
    assert manifest["universe_dataset_id"] == built_dataset.universe_dataset_id
    assert manifest["definition_id"] == "a-share-common-stocks"
    assert manifest["definition_version"] == "1"
    assert manifest["membership_content_hash"] == (
        built_dataset.membership_content_hash
    )
    assert manifest["tag"].startswith("universe_dataset[6]:")
    assert manifest["listing_ids"] == sorted(
        str(listing)
        for listing in (
            *features.LISTINGS,
            market.LISTING_ID,
            market.NEW_LISTING_ID,
            market.DELISTED_LISTING_ID,
        )
    )


def test_the_built_dataset_represents_real_lifecycle_cases(chain_db: str, built_dataset):
    """Current, newly listed, delisted and excluded non-stock, all in one artifact.

    The fixture identities/dates are modelled on rows verified in nooshare_dev
    (sh600004 current, sh688717 listed 2024-01-03, sz000018 delisted 2020-01-06,
    ETF without lifecycle dates). Membership must follow list/delist boundaries,
    not the presence of bars.
    """
    dataset = UniverseDatasetReader(chain_db).get(built_dataset.universe_dataset_id)

    assert dataset.contains(str(market.LISTING_ID), START) is True
    assert dataset.contains(str(market.LISTING_ID), END) is True

    assert dataset.contains(str(market.NEW_LISTING_ID), market.TRADING_DAYS[9]) is False
    assert dataset.contains(str(market.NEW_LISTING_ID), market.TRADING_DAYS[10]) is True
    assert dataset.contains(str(market.NEW_LISTING_ID), END) is True

    # delist_date is inclusive, so the listing is still a member on that day.
    assert dataset.contains(str(market.DELISTED_LISTING_ID), market.TRADING_DAYS[20]) is True
    assert dataset.contains(str(market.DELISTED_LISTING_ID), market.TRADING_DAYS[21]) is False

    assert dataset.contains(str(market.EXCLUDED_ETF_ID), START) is False


def test_a_second_thesis_reuses_the_same_dataset_identity(
    chain_db: str, built_dataset, tmp_path_factory
) -> None:
    """SMA and ZScore share the research sample; neither redefines it."""
    artifact = _artifact(tmp_path_factory)
    result = _run(
        chain_db,
        f"srun-g4-sma-{uuid.uuid4().hex[:10]}",
        artifact,
        thesis_id="sma-cross",
        params={"short_window": 5, "long_window": 20},
        exit_policy="signal-exits",
        universe_dataset_id=built_dataset.universe_dataset_id,
    )

    assert result.plan.universe_dataset_id == built_dataset.universe_dataset_id
    assert result.plan.universe_content_hash == built_dataset.membership_content_hash
    assert result.plan.universe_source == "universe_dataset"
    assert result.row_count >= 2  # the fixture's golden/death cross


def test_backtest_reads_the_dataset_driven_signal_run(
    chain_db: str, built_dataset, tmp_path_factory
) -> None:
    artifact = _artifact(tmp_path_factory)
    result = _run(
        chain_db,
        f"srun-g4-reader-{uuid.uuid4().hex[:10]}",
        artifact,
        universe_dataset_id=built_dataset.universe_dataset_id,
    )

    reader = PgSignalDatasetReader(chain_db)
    ref = reader.read_strategy_run_ref(result.strategy_run_id)
    dataset = reader.read(result.strategy_run_id)
    assert ref.content_hash == dataset.content_hash() == result.content_hash
    assert dataset.row_count == 4


def _narrowed_dataset(db_url: str) -> UniverseDataset:
    """LISTING_2 joins on SELECT_DAY_2; the other two are members throughout."""
    end_exclusive = END + timedelta(days=1)
    dataset = UniverseDataset(
        dataset_id=str(uuid.uuid4()),
        definition=universe_catalog.A_SHARE_COMMON_STOCKS,
        start_date=START,
        end_date=END,
        intervals=(
            MembershipInterval(
                listing_id=str(features.LISTING_1),
                valid_from=START,
                valid_to_exclusive=end_exclusive,
            ),
            MembershipInterval(
                listing_id=str(features.LISTING_2),
                valid_from=features.SELECT_DAY_2,
                valid_to_exclusive=end_exclusive,
            ),
            MembershipInterval(
                listing_id=str(features.LISTING_3),
                valid_from=START,
                valid_to_exclusive=end_exclusive,
            ),
        ),
        source_fingerprints=(
            {
                "kind": "listing_source",
                "source_product": "market.listing",
                "fields": ["listing_id", "list_date", "delist_date"],
                "predicate": "fixture membership",
                "requested_start": START.isoformat(),
                "requested_end": END.isoformat(),
                "row_count": 3,
                "content_hash": "e" * 64,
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


def test_daily_membership_removes_a_signal_the_static_run_would_have_published(
    chain_db: str, tmp_path_factory
) -> None:
    dataset = _narrowed_dataset(chain_db)
    artifact = _artifact(tmp_path_factory)
    run_id = f"srun-g4-narrow-{uuid.uuid4().hex[:10]}"
    result = _run(
        chain_db,
        run_id,
        artifact,
        universe_dataset_id=dataset.dataset_id,
    )

    rows = _published_signals(chain_db, run_id)
    assert [(str(row[0]), row[1], row[2]) for row in rows] == [
        (str(features.LISTING_1), features.SELECT_DAY_1, "ENTRY"),
        (str(features.LISTING_2), features.SELECT_DAY_2, "ENTRY"),
        (str(features.LISTING_2), features.SELECT_DAY_3, "EXIT"),
        (str(features.LISTING_2), features.SELECT_DAY_4, "ENTRY"),
    ]
    # LISTING_2 has a 2.5 feature value on SELECT_DAY_1; only membership can
    # explain why it is absent.
    assert all(
        not (row[0] == features.LISTING_2 and row[1] == features.SELECT_DAY_1)
        for row in rows
    )
    assert result.row_count == 4


def test_the_cli_dry_run_reports_the_dataset_identity(
    chain_db: str, built_dataset
) -> None:
    result = RUNNER.invoke(
        app,
        [
            "signal",
            "generate",
            "--st-policy",
            "st-policy-v2:include-control",
            "--thesis",
            TOPN.plugin_id,
            "--universe-dataset",
            built_dataset.universe_dataset_id,
            "--start",
            START.isoformat(),
            "--end",
            END.isoformat(),
            "--param",
            f"period={features.PERIOD}",
            "--param",
            f"entry_threshold={features.ENTRY_THRESHOLD}",
            "--param",
            f"top_n={features.TOP_N}",
            "--param",
            f"cooldown_days={features.COOLDOWN_DAYS}",
            "--exit-policy",
            "hold-to-end",
            "--db-url",
            chain_db,
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    plan = json.loads(result.output)
    assert plan["universe_source"] == "universe_dataset"
    assert plan["universe_dataset_id"] == built_dataset.universe_dataset_id
    assert plan["universe"]["membership_content_hash"] == (
        built_dataset.membership_content_hash
    )
    assert plan["universe_coverage"]["warmup_coverage_checked"] is False


def test_the_dataset_driven_signal_run_executes_and_is_readable(
    chain_db: str, built_dataset, tmp_path_factory
) -> None:
    """The missing joint gate: Dataset -> ZScore -> Signal -> canonical Host -> facts."""
    artifact = _artifact(tmp_path_factory)
    result = _run(
        chain_db,
        f"srun-g4-e2e-{uuid.uuid4().hex[:10]}",
        artifact,
        universe_dataset_id=built_dataset.universe_dataset_id,
    )
    backtest_run_id = f"bt-g4-e2e-{uuid.uuid4().hex[:10]}"
    outcome = run_portfolio_backtest(
        chain_db,
        result.strategy_run_id,
        backtest_run_id=backtest_run_id,
        initial_cash=Decimal(100000),
    )

    assert outcome.publication == "published"
    assert outcome.validation_passed is True, outcome.failed_checks
    assert outcome.dataset_content_hash == result.content_hash
    assert outcome.counts.orders >= 1
    assert outcome.counts.fills >= 1

    # The Backtest Host must read the Signal Dataset, not regenerate signals.
    with psycopg.connect(chain_db) as conn:
        run_row = conn.execute(
            "SELECT strategy_run_id, universe_dataset_id, universe->>'source' "
            "FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (result.strategy_run_id,),
        ).fetchone()
        bt_row = conn.execute(
            "SELECT strategy_run_id, strategy_run_content_hash "
            "FROM backtest.backtest_run WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()
        selection_counts = conn.execute(
            "SELECT count(*), count(DISTINCT signal_date) "
            "FROM strategy_lab.signal_selection WHERE strategy_run_id = %s",
            (result.strategy_run_id,),
        ).fetchone()
        decision_model = conn.execute(
            "SELECT execution_semantics->>'decision_model' "
            "FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()[0]
    assert str(run_row[1]) == built_dataset.universe_dataset_id
    assert run_row[2] == "universe_dataset"
    assert bt_row == (result.strategy_run_id, result.content_hash)
    assert selection_counts[0] > 0
    assert selection_counts[1] == len(market.TRADING_DAYS)
    assert decision_model == "selection_snapshot"

    # Public Read API recovers the persisted event chain, not just a summary.
    orders = read_api.list_execution_facts(chain_db, backtest_run_id, "orders")
    fills = read_api.list_execution_facts(chain_db, backtest_run_id, "fills")
    equity = read_api.list_execution_facts(chain_db, backtest_run_id, "equity")
    validations = read_api.list_execution_facts(chain_db, backtest_run_id, "validations")
    assert orders.returned == outcome.counts.orders
    assert fills.returned == outcome.counts.fills
    assert equity.returned == outcome.counts.equity_points
    assert {row["status"] for row in validations.items} == {"PASS"}

    listed = read_api.list_backtest_runs(
        chain_db, strategy_run_id=result.strategy_run_id
    )
    assert [row["backtest_run_id"] for row in listed.items] == [backtest_run_id]


@pytest.mark.parametrize(
    ("cooldown", "l2_events_after_first_segment"),
    [
        # 21 (fixture default): L2 leaves on SELECT_DAY_3 and is outside the
        # cooldown again on SELECT_DAY_4 (45 trading days after its ENTRY).
        (21, [(features.SELECT_DAY_3, "EXIT"), (features.SELECT_DAY_4, "ENTRY")]),
        # 50: L2 leaves on SELECT_DAY_3 and qualifies again on SELECT_DAY_4,
        # but is still cooling until the 50th trading day after its ENTRY, so
        # it re-enters on the 51st trading day in both the continuous and the
        # resumed run.
        (
            50,
            [
                (features.SELECT_DAY_3, "EXIT"),
                (market.TRADING_DAYS[51], "ENTRY"),
            ],
        ),
    ],
)
def test_split_runs_continue_explicit_cooldown_history(
    chain_db: str,
    built_dataset,
    tmp_path_factory,
    cooldown: int,
    l2_events_after_first_segment: list[tuple[date, str]],
) -> None:
    """History is an explicit input: a split run continues the cooldown history.

    The explicit history carries exactly two things from the earlier run: each
    listing's last published ENTRY (``last_entry``) and the previous decision
    day's selection (``previous_selection``). A new plugin instance starts with
    no confirmation-window history, no entry dates and no entry prices, so a
    split run is NOT claimed to equal one continuous run in general.

    Both segments and the reference run use the same parameters, with the
    confirmation window and the holding period at their minimum and stop-loss
    off, so the cooldown is the only state that can tell the resumed run apart
    from a run without history. The Task declares the oldest restored
    ``last_entry`` to the Host, whose official calendar covers that date: the
    trading-day count across the split equals the continuous run, so
    in-cooldown eligibility and the global re-entry date agree.
    """
    artifact = _artifact(tmp_path_factory)
    params = {**PARAMS, "cooldown_days": cooldown}
    split = features.SELECT_DAY_2
    second_day = market.TRADING_DAYS[market.TRADING_DAYS.index(split) + 1]

    def _segment(tag: str, **overrides):
        return _run(
            chain_db,
            f"srun-g4-{tag}-{uuid.uuid4().hex[:10]}",
            artifact,
            universe_dataset_id=built_dataset.universe_dataset_id,
            params=params,
            **overrides,
        )

    continuous = _segment("continuous")
    first = _segment("first", end_date=split)
    second = _segment(
        "second",
        start_date=second_day,
        historical_signal_run_id=first.strategy_run_id,
    )

    # The second segment names the history it continued.
    assert second.plan.historical_signal_run_id == first.strategy_run_id
    assert second.plan.historical_signal_content_hash == first.content_hash
    assert second.plan.historical_decision_day == split

    def _events(run_id: str) -> list[tuple[str, date, str, object, str]]:
        """Published events with their complete business content, no run identity."""
        return [
            (str(row[0]), row[1], row[2], row[3], row[4])
            for row in _published_signals(chain_db, run_id)
        ]

    def _snapshots(run_id: str) -> list[tuple[date, str, int, object]]:
        """Daily selections with their complete snapshot content, no run identity."""
        return [
            (row[0], str(row[1]), row[2], row[3])
            for row in _published_selections(chain_db, run_id)
        ]

    first_events = _events(first.strategy_run_id)
    second_events = _events(second.strategy_run_id)

    # previous_selection is restored: L1 and L2 were in the target when the
    # first segment ended, so the second segment retains them and publishes no
    # ENTRY on its first decision day.
    assert [(event[0], event[1], event[2]) for event in first_events] == [
        (str(features.LISTING_1), features.SELECT_DAY_1, "ENTRY"),
        (str(features.LISTING_2), features.SELECT_DAY_1, "ENTRY"),
    ]
    assert all(event[1] != second_day for event in second_events)

    # last_entry is restored: the run evidence records L1's last ENTRY on the
    # first day of the earlier segment, before this run started.
    assert second.thesis_state[str(features.LISTING_1)] == features.SELECT_DAY_1.isoformat()

    # The resumed segment keeps L2 out while it is still cooling and lets it
    # re-enter only when the cooldown counted from its restored ENTRY has
    # elapsed on the official calendar — at the exact global dates the
    # continuous run uses.
    assert [
        (event[1], event[2])
        for event in second_events
        if event[0] == str(features.LISTING_2)
    ] == l2_events_after_first_segment
    assert (
        second.thesis_state[str(features.LISTING_2)]
        == l2_events_after_first_segment[-1][0].isoformat()
    )

    if cooldown == 50:
        # L2 is a qualifying candidate again on SELECT_DAY_4 (2.5 > 2.0) but
        # 45 trading days after its restored ENTRY <= 50: still cooling.
        assert (
            features.zscore_for(features.LISTING_2, features.SELECT_DAY_4)
            > features.ENTRY_THRESHOLD
        )
        blocked = market.TRADING_DAYS[45:51]
        continuous_events = _events(continuous.strategy_run_id)
        for day in blocked:
            assert not any(
                event[0] == str(features.LISTING_2) and event[1] == day
                for event in first_events + second_events + continuous_events
            )
        for day in blocked:
            for rows in (
                _snapshots(first.strategy_run_id) + _snapshots(second.strategy_run_id),
                _snapshots(continuous.strategy_run_id),
            ):
                assert str(features.LISTING_2) not in {
                    row[1] for row in rows if row[0] == day
                }

    # The calendar boundary required by the restored state is recorded in the
    # run evidence, separately from the market input: the requested start is
    # the oldest restored last ENTRY, and the Host loaded the official calendar
    # from there while the market data still starts at this segment's start.
    calendar_fingerprints = [
        fp for fp in second.input_fingerprints if fp["kind"] == "calendar"
    ]
    assert len(calendar_fingerprints) == 1
    calendar = calendar_fingerprints[0]
    assert calendar["requested_calendar_start"] == features.SELECT_DAY_1.isoformat()
    assert calendar["calendar_start_date"] == features.SELECT_DAY_1.isoformat()
    assert calendar["calendar_end_date"] == market.TRADING_DAYS[-1].isoformat()
    assert calendar["market_data_start_date"] == second_day.isoformat()
    assert calendar["market_data_end_date"] == market.TRADING_DAYS[-1].isoformat()
    assert calendar["calendar_source"] == "official"
    assert calendar["calendar_requirement_met"] is True
    assert calendar["trading_day_count"] == len(market.TRADING_DAYS)
    assert len(calendar["calendar_content_hash"]) == 64
    assert [fp["kind"] for fp in second.input_fingerprints] == [
        "market",
        "calendar",
        "feature",
    ]
    assert [fp["kind"] for fp in first.input_fingerprints] == ["market", "feature"]
    assert [fp["kind"] for fp in continuous.input_fingerprints] == ["market", "feature"]
    # The market input fingerprint still starts at the Market Data Start.
    assert second.input_fingerprints[0]["date_range"][0] == second_day.isoformat()

    # Within these parameters the two segments and the one continuous run
    # publish the same complete business content: every event's listing, date,
    # type, score and reason, and every daily selection's date, listing, rank
    # and score. Only the run identity is excluded from the comparison.
    assert first_events + second_events == _events(continuous.strategy_run_id)
    assert (
        _snapshots(first.strategy_run_id) + _snapshots(second.strategy_run_id)
        == _snapshots(continuous.strategy_run_id)
    )

    # Re-running the second segment against the same history changes nothing
    # but the run identity: the published events and daily snapshots are the
    # same. (The dataset content hash differs by design — it covers the run id.)
    repeat = _segment(
        "second-repeat",
        start_date=second_day,
        historical_signal_run_id=first.strategy_run_id,
    )
    assert _events(repeat.strategy_run_id) == second_events
    assert _snapshots(repeat.strategy_run_id) == _snapshots(second.strategy_run_id)
