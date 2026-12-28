"""Non-skipping cross-repo PostgreSQL integration: the whole product chain.

This is the acceptance the task book demands: not mocks, not a shared DEV
database that may or may not contain the right rows, but a disposable database
built from the warehouse migration chain, loaded with deterministic fixtures,
then driven through

    real Plugin Artifact (wheel + SHA-256 at a real commit)
      -> StrategyRun + immutable Signal Dataset            (strategy_lab.*)
      -> Backtest Preflight (identity / schema / hash)
      -> canonical execution kernel on dual sealed clocks
      -> independent accounting validation
      -> full execution fact chain                          (backtest.*)
      -> every stored row re-read and reconciled

Skip policy: with ``BACKTEST_REQUIRE_DB=1`` (set in CI) an unavailable database
or warehouse checkout FAILS the test. Without it, the test skips locally so a
developer without PostgreSQL is not blocked — and a skip is reported as a skip.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import psycopg
import pytest
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.tasks.run_portfolio_backtest import run_portfolio_backtest

from nooshare_core.strategy.contract.artifact import build_plugin_artifact, repo_commit
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunRequest,
    generate_signal_run,
)
from nooshare_core.strategy.theses import catalog
from tests.strategy.integration import ci_market_fixtures as fixtures
from tests.strategy.integration.conftest import REQUIRE_DB

SMA = catalog.resolve("sma-cross")
INITIAL_CASH = Decimal("1000000")
# Default CostModel: 2.5bp commission, 5bp stamp on sells, 5bp slippage.
BUY_SLIPPAGE = Decimal("1.0005")
SELL_SLIPPAGE = Decimal("0.9995")


@pytest.fixture(scope="module")
def chain_db(warehouse_db: str) -> str:
    """The shared disposable database, loaded with the deterministic market slice."""
    with psycopg.connect(warehouse_db) as conn:
        fixtures.install(conn)
    return warehouse_db


def test_cross_repo_chain_on_a_clean_database(chain_db: str, tmp_path_factory) -> None:
    db_url = chain_db
    listing = str(fixtures.LISTING_ID)
    start, end = fixtures.TRADING_DAYS[0], fixtures.TRADING_DAYS[-1]

    # --- Strategy: real artifact, real StrategyRun, immutable dataset --------
    artifact = build_plugin_artifact(
        SMA.plugin_id,
        SMA.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("ci-artifacts"),
        require_clean_tree=False,
    )
    _, tree_clean = repo_commit()
    if REQUIRE_DB and not tree_clean:
        pytest.fail("CI must build artifacts from a clean checkout")

    srid = f"srun-ci-{uuid.uuid4().hex[:10]}"
    btrid = f"bt-ci-{uuid.uuid4().hex[:10]}"
    strategy_result = generate_signal_run(
        SignalRunRequest(
            thesis_id=SMA.plugin_id,
            universe=Universe.of([listing]),
            start_date=start,
            end_date=end,
            db_url=db_url,
            st_policy="st-policy-v2:include-control",
            params={"short_window": 5, "long_window": 20},
            strategy_run_id=srid,
            artifact=artifact,
        )
    )
    assert strategy_result.identity_verification == "VERIFIED"
    assert strategy_result.signal_count >= 2
    assert strategy_result.entry_count >= 1, "fixture must produce a golden cross"
    assert strategy_result.exit_count >= 1, "fixture must produce a death cross"

    # --- Backtest: Preflight, canonical kernel, validation, publication -----
    outcome = run_portfolio_backtest(
        db_url, srid,
        backtest_run_id=btrid,
        initial_cash=INITIAL_CASH,
        allocation="fixed-shares:100",
    )
    assert outcome.publication == "published"
    assert outcome.validation_passed is True, outcome.failed_checks
    assert outcome.counts.orders >= 1
    assert outcome.counts.fills >= 1
    assert outcome.counts.validations == 9

    # --- Re-read every fact from the database and reconcile -----------------
    with psycopg.connect(db_url) as conn:
        identity = conn.execute(
            "SELECT identity_verification, plugin_artifact_sha256, "
            "strategy_repo_commit_hash, contract_version, signal_dataset_content_hash "
            "FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (srid,),
        ).fetchone()
        run_row = conn.execute(
            "SELECT strategy_run_content_hash, start_date, end_date, initial_cash, "
            "final_cash, final_equity, universe_size, replayability "
            "FROM backtest.backtest_run WHERE backtest_run_id = %s",
            (btrid,),
        ).fetchone()
        ledger_sum = conn.execute(
            "SELECT COALESCE(SUM(cash_delta), 0) FROM backtest.cash_ledger "
            "WHERE backtest_run_id = %s AND kind IN ('BUY','SELL')",
            (btrid,),
        ).fetchone()[0]
        statuses = {
            row[0]
            for row in conn.execute(
                "SELECT status FROM backtest.validation_result WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchall()
        }
        equity_days = {
            row[0]
            for row in conn.execute(
                "SELECT trade_date FROM backtest.equity_point WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchall()
        }
        fills = conn.execute(
            "SELECT trade_date, side, shares, price FROM backtest.fill_event "
            "WHERE backtest_run_id = %s ORDER BY trade_date, fill_seq",
            (btrid,),
        ).fetchall()
        manifest = conn.execute(
            "SELECT execution_engine, execution_semantics FROM backtest.run_manifest "
            "WHERE backtest_run_id = %s",
            (btrid,),
        ).fetchone()

    # identity is real and, on a clean checkout, verified
    assert identity[0] == ("VERIFIED" if tree_clean else "UNVERIFIED")
    assert identity[1] == artifact.sha256 and len(identity[1]) == 64
    assert identity[2] == artifact.strategy_repo_commit_hash
    assert identity[3] == PLUGIN_CONTRACT_VERSION
    assert identity[4] == strategy_result.content_hash == run_row[0]

    # accounting reconciles from stored rows alone
    assert Decimal(run_row[3]) + Decimal(ledger_sum) == Decimal(run_row[4])
    assert statuses == {"PASS"}

    # time advanced on the OFFICIAL calendar: one equity point per trading day in
    # the run window, including the day whose bars are missing
    run_start, run_end = run_row[1], run_row[2]
    expected_days = {d for d in fixtures.TRADING_DAYS if run_start <= d <= run_end}
    assert equity_days == expected_days
    assert fixtures.NO_BAR_DAY in expected_days

    # nothing can fill on a day with no bar — no fabrication, no jumping ahead
    assert all(trade_date != fixtures.NO_BAR_DAY for trade_date, *_ in fills)

    # every fill price is the RAW open with the documented slippage, never HFQ
    raw_open = {day: open_price for day, open_price, *_ in fixtures.raw_bars()}
    for trade_date, side, shares, price in fills:
        reference = Decimal(str(raw_open[trade_date]))
        factor = BUY_SLIPPAGE if side == "BUY" else SELL_SLIPPAGE
        expected = (reference * factor).quantize(Decimal("0.000001"))
        assert Decimal(price) == expected, (
            f"{trade_date} {side}: fill {price} != Raw open {reference} x {factor}"
        )
        assert shares == 100  # fixed-shares allocation, A-share lot

    # execution semantics are disclosed, not implicit
    assert manifest[0].startswith("canonical-kernel-v")
    assert manifest[1]["allocation_policy"] == "fixed_shares"
    assert manifest[1]["listing_identity_source"] == "marketdata_resolver"
    assert manifest[1]["price_convention"] == "hfq_research_raw_execution_raw_mark"
    assert run_row[6] == 1  # single-listing universe
    assert run_row[7] == "FULL"  # the frozen evidence bundle embeds every consumed input


def test_signal_evaluation_mode_on_the_same_dataset(chain_db: str) -> None:
    """Signal Evaluation runs as its own mode, with its own identity and no account.

    Uses the same published Signal Dataset shape as the portfolio chain, but
    asserts the research-only contract: an evaluation_run_id (never a
    backtest_run_id), per-horizon statistics over each horizon's own sample,
    honest exclusions, and zero account facts.
    """
    from nooshare_core.backtest.tasks.evaluate_signal_run import evaluate_signal_run

    db_url = chain_db
    listing = str(fixtures.LISTING_ID)
    start, end = fixtures.TRADING_DAYS[0], fixtures.TRADING_DAYS[-1]
    srid = f"srun-ci-eval-{uuid.uuid4().hex[:10]}"
    eval_id = f"eval-ci-{uuid.uuid4().hex[:10]}"
    horizons = (1, 5, 10, 20)
    try:
        generate_signal_run(
            SignalRunRequest(
                thesis_id=SMA.plugin_id,
                universe=Universe.of([listing]),
                start_date=start,
                end_date=end,
                db_url=db_url,
                st_policy="st-policy-v2:include-control",
                params={"short_window": 5, "long_window": 20},
                strategy_run_id=srid,
                strategy_repo_commit_hash="a" * 40,
                plugin_artifact_sha256="b" * 64,
                contract_version=PLUGIN_CONTRACT_VERSION,
            )
        )
        outcome = evaluate_signal_run(
            db_url, srid, evaluation_run_id=eval_id, horizons=horizons
        )
        assert outcome.publication == "published"
        assert outcome.result.signal_count >= 2
        assert outcome.result.row_count == outcome.result.signal_count * len(horizons)
        assert outcome.result.universe_size == 1
        assert {s.horizon_days for s in outcome.summaries} == set(horizons)

        with psycopg.connect(db_url) as conn:
            head = conn.execute(
                "SELECT strategy_run_id, strategy_run_content_hash, price_convention, "
                "reference_basis, signal_count, row_count, replayability "
                "FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (eval_id,),
            ).fetchone()
            status_counts = dict(
                conn.execute(
                    "SELECT status, count(*) FROM backtest.signal_forward_return "
                    "WHERE evaluation_run_id = %s GROUP BY status",
                    (eval_id,),
                ).fetchall()
            )
            null_violations = conn.execute(
                "SELECT count(*) FROM backtest.signal_forward_return "
                "WHERE evaluation_run_id = %s "
                "AND ((status = 'OK') <> (forward_return IS NOT NULL))",
                (eval_id,),
            ).fetchone()[0]
            summaries = conn.execute(
                "SELECT horizon_days, sample_count, excluded_count, mean_return, win_rate "
                "FROM backtest.signal_evaluation_summary WHERE evaluation_run_id = %s "
                "ORDER BY horizon_days",
                (eval_id,),
            ).fetchall()
            account_rows = conn.execute(
                "SELECT (SELECT count(*) FROM backtest.backtest_run WHERE backtest_run_id = %s) "
                "+ (SELECT count(*) FROM backtest.order_event WHERE backtest_run_id = %s) "
                "+ (SELECT count(*) FROM backtest.cash_ledger WHERE backtest_run_id = %s) "
                "+ (SELECT count(*) FROM backtest.equity_point WHERE backtest_run_id = %s)",
                (eval_id, eval_id, eval_id, eval_id),
            ).fetchone()[0]

        assert head[0] == srid
        assert head[2] == "hfq_research" and head[3] == "decision_close"
        assert head[4] == outcome.result.signal_count
        assert head[5] == outcome.result.row_count
        assert head[6] == "LIMITED"
        # a return exists exactly for observed signals; everything else is an
        # explicit exclusion, never a fabricated zero
        assert null_violations == 0
        assert sum(status_counts.values()) == outcome.result.row_count
        assert set(status_counts) <= {"OK", "NOT_MATURED", "NO_BAR", "NO_REFERENCE"}
        assert "OK" in status_counts, "fixture must produce matured observations"
        for horizon_days, sample_count, excluded_count, mean_return, win_rate in summaries:
            if sample_count == 0:
                assert mean_return is None and win_rate is None
            else:
                assert mean_return is not None and win_rate is not None
                assert Decimal(0) <= Decimal(win_rate) <= Decimal(1)
            assert sample_count + excluded_count >= 0
            assert horizon_days in horizons
        # research mode created no account facts at all
        assert account_rows == 0

        # re-publishing the identical evaluation is a no-op duplicate
        again = evaluate_signal_run(
            db_url, srid, evaluation_run_id=eval_id, horizons=horizons
        )
        assert again.publication == "duplicate"
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (eval_id,),
            )
            conn.execute(
                "DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s", (srid,)
            )
            conn.execute(
                "DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s", (srid,)
            )
            conn.commit()
