"""Full product-chain E2E on real DEV data: Strategy Provider -> Backtest Host.

This is the spine the task book asks for, exercised end to end against a real
PostgreSQL database and real Marketdata rows:

    real Plugin Artifact (wheel + SHA-256 at a real commit)
      -> generate_signal_run -> immutable Signal Dataset in strategy_lab.*
      -> Backtest run_portfolio_backtest Task (Preflight identity/hash)
      -> canonical execution kernel (dual sealed HFQ/Raw clocks, official calendar)
      -> independent accounting validation
      -> atomic publication of the whole backtest.* fact chain
      -> stored rows re-reconciled from the database, not from memory

Skips when nooshare_dev or the fixture listing's HFQ data is unavailable; a skip
is reported as a skip. Test rows are deleted in teardown and no existing research
data is touched.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.tasks.run_portfolio_backtest import run_portfolio_backtest

from nooshare_core.strategy.contract.artifact import REPO_ROOT, build_plugin_artifact, repo_commit
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunRequest,
    generate_signal_run,
)
from nooshare_core.strategy.theses import catalog
from nooshare_core.backtest.historical_runtime.universe import Universe

SMA = catalog.resolve("sma-cross")

DB_URL = os.environ.get("DATABASE_URL")
LISTING = "a98fb123-6bdd-437f-aa25-8faca342bdb8"  # market.listing sh600004
START, END = date(2024, 1, 2), date(2024, 12, 31)
INITIAL_CASH = Decimal(1000000)


def _pg_ready() -> bool:
    if not DB_URL:
        return False
    if DB_URL.rstrip("/").rsplit("/", 1)[-1] in {
        "nooshare_dev", "nooshare_stable", "nooshare", "postgres", "template1"
    }:
        return False
    try:
        with psycopg.connect(DB_URL, connect_timeout=3) as conn:
            rows = conn.execute(
                "SELECT count(*) FROM market.daily_bar_hfq "
                "WHERE listing_id = %s AND adjustment_method = 'HFQ' "
                "AND trade_date BETWEEN %s AND %s",
                (uuid.UUID(LISTING), START, END),
            ).fetchone()[0]
            raw = conn.execute(
                "SELECT count(*) FROM market.daily_bar "
                "WHERE listing_id = %s AND trade_date BETWEEN %s AND %s",
                (uuid.UUID(LISTING), START, END),
            ).fetchone()[0]
            facts = conn.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'backtest' AND table_name IN "
                "('order_event', 'fill_event', 'cash_ledger', 'equity_point', "
                "'validation_result')"
            ).fetchone()[0]
            return int(rows) >= 60 and int(raw) >= 60 and int(facts) == 5
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


pytestmark = pytest.mark.skipif(
    not _pg_ready(),
    reason="nooshare_dev, sh600004 HFQ/Raw data or backtest fact tables unavailable",
)


def _cleanup(strategy_run_id: str) -> None:
    with psycopg.connect(DB_URL) as conn:
        conn.execute(
            "DELETE FROM backtest.backtest_run WHERE strategy_run_id = %s",
            (strategy_run_id,),
        )
        conn.execute(
            "DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s",
            (strategy_run_id,),
        )
        conn.execute(
            "DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (strategy_run_id,),
        )
        conn.commit()


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    """Publish one real StrategyRun, then run the Host Task over it."""
    srid = f"srun-chain-{uuid.uuid4().hex[:10]}"
    btrid = f"bt-chain-{uuid.uuid4().hex[:10]}"
    artifact = build_plugin_artifact(
        SMA.plugin_id,
        SMA.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("chain-artifacts"),
        require_clean_tree=False,
    )
    try:
        strategy_result = generate_signal_run(
            SignalRunRequest(
                thesis_id=SMA.plugin_id,
                universe=Universe.of([LISTING]),
                start_date=START,
                end_date=END,
                db_url=DB_URL,
                st_policy="st-policy-v2:include-control",
                params={"short_window": 5, "long_window": 20},
                strategy_run_id=srid,
                artifact=artifact,
            )
        )
        outcome = run_portfolio_backtest(
            DB_URL,
            srid,
            backtest_run_id=btrid,
            initial_cash=INITIAL_CASH,
            allocation="fixed-shares:100",
        )
        yield srid, btrid, artifact, strategy_result, outcome
    finally:
        _cleanup(srid)


def test_strategy_run_records_real_artifact_identity(chain) -> None:
    srid, _, artifact, strategy_result, _ = chain
    _, tree_clean = repo_commit(REPO_ROOT)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()

    with psycopg.connect(DB_URL) as conn:
        row = conn.execute(
            "SELECT plugin_id, plugin_version, strategy_repo_commit_hash, "
            "plugin_artifact_sha256, contract_version, identity_verification, "
            "signal_dataset_content_hash, signal_dataset_row_count, status "
            "FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (srid,),
        ).fetchone()

    assert row[0] == SMA.plugin_id and row[1] == SMA.plugin_version
    assert row[2] == head == artifact.strategy_repo_commit_hash
    assert row[3] == artifact.sha256 and len(row[3]) == 64
    assert row[4] == PLUGIN_CONTRACT_VERSION
    # a clean checkout publishes VERIFIED; a dirty one must stay UNVERIFIED
    assert row[5] == ("VERIFIED" if tree_clean else "UNVERIFIED")
    assert row[6] == strategy_result.content_hash
    assert row[7] == strategy_result.signal_count >= 1
    assert row[8] == "COMPLETED"


def test_host_task_publishes_a_validated_run(chain) -> None:
    srid, btrid, _, strategy_result, outcome = chain
    assert outcome.strategy_run_id == srid
    assert outcome.backtest_run_id == btrid
    assert outcome.dataset_content_hash == strategy_result.content_hash
    assert outcome.publication == "published"
    assert outcome.validation_passed is True, outcome.failed_checks
    assert outcome.manifest.execution_engine.startswith("canonical-kernel-v")
    assert outcome.manifest.input_separation == "dual_provenanced"
    assert outcome.manifest.replayability.value == "FULL"  # frozen evidence bundle embeds inputs
    assert outcome.counts.orders >= 1
    assert outcome.counts.fills >= 1
    assert outcome.counts.equity_points > 0
    assert outcome.counts.validations == 9


def test_published_facts_reconcile_in_the_database(chain) -> None:
    """Recompute cash and equity from stored rows, not from the run summary."""
    _, btrid, _, _, outcome = chain
    with psycopg.connect(DB_URL) as conn:
        initial, final_cash, final_equity, stored_hash = conn.execute(
            "SELECT initial_cash, final_cash, final_equity, signal_dataset_fingerprint "
            "FROM backtest.backtest_run WHERE backtest_run_id = %s",
            (btrid,),
        ).fetchone()
        ledger_sum = conn.execute(
            "SELECT COALESCE(SUM(cash_delta), 0) FROM backtest.cash_ledger "
            "WHERE backtest_run_id = %s AND kind IN ('BUY', 'SELL')",
            (btrid,),
        ).fetchone()[0]
        last_day, last_cash, last_total = conn.execute(
            "SELECT trade_date, cash, total_asset FROM backtest.equity_point "
            "WHERE backtest_run_id = %s ORDER BY trade_date DESC LIMIT 1",
            (btrid,),
        ).fetchone()
        market_value = conn.execute(
            "SELECT COALESCE(SUM(market_value), 0) FROM backtest.position_snapshot "
            "WHERE backtest_run_id = %s AND trade_date = %s",
            (btrid, last_day),
        ).fetchone()[0]
        statuses = {
            row[0]
            for row in conn.execute(
                "SELECT status FROM backtest.validation_result WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchall()
        }
        semantics = conn.execute(
            "SELECT execution_semantics FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (btrid,),
        ).fetchone()[0]
        fill_count = conn.execute(
            "SELECT count(*) FROM backtest.fill_event WHERE backtest_run_id = %s", (btrid,)
        ).fetchone()[0]

    assert stored_hash == outcome.dataset_content_hash
    assert Decimal(initial) + Decimal(ledger_sum) == Decimal(final_cash)
    assert Decimal(last_cash) + Decimal(market_value) == Decimal(last_total)
    assert Decimal(last_total) == Decimal(final_equity)
    assert statuses == {"PASS"}
    assert semantics["allocation_policy"] == "fixed_shares"
    assert semantics["price_convention"] == "hfq_research_raw_execution_raw_mark"
    assert semantics["listing_identity_source"] == "marketdata_resolver"
    assert fill_count == outcome.counts.fills


def test_republishing_the_same_run_is_a_duplicate(chain) -> None:
    srid, btrid, _, _, _ = chain
    again = run_portfolio_backtest(
        DB_URL,
        srid,
        backtest_run_id=btrid,
        initial_cash=INITIAL_CASH,
        allocation="fixed-shares:100",
    )
    assert again.publication == "duplicate"
    assert again.counts.orders == 0  # nothing written twice

    with psycopg.connect(DB_URL) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM backtest.order_event WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchone()[0]
            == again.manifest.order_count
        )


def test_a_different_allocation_is_a_different_run(chain) -> None:
    """Same dataset, other execution semantics -> new run id, disclosed separately."""
    srid, _, _, _, first = chain
    other_id = f"bt-chain-frac-{uuid.uuid4().hex[:8]}"
    try:
        other = run_portfolio_backtest(
            DB_URL,
            srid,
            backtest_run_id=other_id,
            initial_cash=INITIAL_CASH,
            allocation="fixed-fraction:0.2",
        )
        assert other.publication == "published"
        assert other.manifest.execution_semantics["allocation_policy"] == "fixed_fraction"
        assert other.dataset_content_hash == first.dataset_content_hash
        assert other.counts.fills >= 1
        with psycopg.connect(DB_URL) as conn:
            shares = conn.execute(
                "SELECT shares FROM backtest.fill_event WHERE backtest_run_id = %s "
                "ORDER BY trade_date, fill_seq LIMIT 1",
                (other_id,),
            ).fetchone()[0]
        assert shares != 100  # fraction sizing differs from the fixed-lot run
    finally:
        with psycopg.connect(DB_URL) as conn:
            conn.execute(
                "DELETE FROM backtest.backtest_run WHERE backtest_run_id = %s", (other_id,)
            )
            conn.commit()
