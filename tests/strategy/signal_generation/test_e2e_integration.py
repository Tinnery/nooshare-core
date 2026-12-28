"""Single-listing cross-repo end-to-end on real DEV market data (mandate: DEV uses real quotes).

Flow under test:
  Strategy SMA plugin (via Backtest public Runtime API) -> publish immutable
  Signal Dataset to strategy_lab.* -> Backtest PgSignalDatasetReader verifies
  StrategyRun identity + content hash -> Portfolio Backtest -> persist
  backtest.backtest_run + backtest.run_manifest.

Skips when nooshare_dev / the fixture listing's HFQ data is unavailable, so a
skip is never reported as a pass. Test rows are deleted in teardown (additive
only; no existing research data is touched).
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal

import pytest

psycopg = pytest.importorskip("psycopg")

from nooshare_core.backtest.historical_runtime.market_loader import load_dual_market_clocks
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader, write_backtest_run
from nooshare_core.backtest.historical_runtime.runner import BacktestRunner
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunRequest,
    generate_signal_run,
)

DB_URL = os.environ.get("DATABASE_URL")
LISTING = "a98fb123-6bdd-437f-aa25-8faca342bdb8"  # market.listing sh600004 (stock, HFQ-covered)
START, END = date(2024, 1, 2), date(2024, 12, 31)


def _pg_ready() -> bool:
    if not DB_URL:
        return False
    if DB_URL.rstrip("/").rsplit("/", 1)[-1] in {
        "nooshare_dev", "nooshare_stable", "nooshare", "postgres", "template1"
    }:
        return False
    try:
        with psycopg.connect(DB_URL, connect_timeout=3) as conn:
            n = conn.execute(
                "SELECT count(*) FROM market.daily_bar_hfq "
                "WHERE listing_id = %s AND adjustment_method = 'HFQ' "
                "AND trade_date BETWEEN %s AND %s",
                (uuid.UUID(LISTING), START, END),
            ).fetchone()[0]
            return int(n) >= 60
    except Exception:  # noqa: BLE001 - connectivity probe: any failure means "not ready"
        return False


pytestmark = pytest.mark.skipif(
    not _pg_ready(), reason="nooshare_dev or sh600004 HFQ data unavailable"
)


def _cleanup(strategy_run_id: str) -> None:
    with psycopg.connect(DB_URL) as conn:
        conn.execute(
            "DELETE FROM backtest.run_manifest WHERE backtest_run_id IN "
            "(SELECT backtest_run_id FROM backtest.backtest_run WHERE strategy_run_id = %s)",
            (strategy_run_id,),
        )
        conn.execute(
            "DELETE FROM backtest.backtest_run WHERE strategy_run_id = %s", (strategy_run_id,)
        )
        conn.execute(
            "DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s",
            (strategy_run_id,),
        )
        conn.execute(
            "DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s", (strategy_run_id,)
        )
        conn.commit()


def test_e2e_strategy_to_backtest_real_data():
    srid = f"e2e-{uuid.uuid4().hex[:10]}"
    try:
        # 1) Strategy: generate signals via Backtest public API and publish.
        result = generate_signal_run(
            SignalRunRequest(
                thesis_id="sma-cross",
                universe=Universe.of([LISTING]),
                start_date=START,
                end_date=END,
                db_url=DB_URL,
                st_policy="st-policy-v2:include-control",
                params={"short_window": 5, "long_window": 20},
                strategy_run_id=srid,
                strategy_repo_commit_hash="test-commit",
                plugin_artifact_sha256="test-sha256",
                contract_version=PLUGIN_CONTRACT_VERSION,
            )
        )
        # Placeholder identity strings are recorded honestly, never laundered.
        assert result.identity_verification == "UNVERIFIED"
        assert result.signal_count > 0, "expected SMA crosses over a full year"
        assert result.entry_count >= 1 and result.exit_count >= 1
        assert result.row_count == result.signal_count

        # 2) Backtest: read-only consume with Preflight hash verification.
        reader = PgSignalDatasetReader(DB_URL)
        ref = reader.read_strategy_run_ref(srid)
        dataset = reader.read(srid)  # raises PreflightError on hash/count mismatch
        assert dataset.content_hash() == result.content_hash
        assert ref.content_hash == result.content_hash
        assert dataset.row_count == result.signal_count

        # 3) Backtest: portfolio run + persist its own backtest.* rows.
        research, raw = load_dual_market_clocks(DB_URL, LISTING, START, END)
        btrid = f"bt-{uuid.uuid4().hex[:10]}"
        runner = BacktestRunner(
            research, LISTING, Decimal(1000000), btrid, raw_execution_clock=raw
        )
        manifest = runner.run(dataset, START, END, strategy_run_ref=ref)
        write_backtest_run(DB_URL, runner.build_backtest_run(manifest), manifest)

        # 4) Dual identity + persisted evidence.
        assert manifest.backtest_run_id == btrid
        assert manifest.strategy_run_ref.strategy_run_id == srid
        assert manifest.backtest_run_id != srid
        assert manifest.order_count >= 1

        with psycopg.connect(DB_URL) as conn:
            run_row = conn.execute(
                "SELECT strategy_run_id, strategy_run_content_hash, replayability "
                "FROM backtest.backtest_run WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchone()
            man_row = conn.execute(
                "SELECT signal_count, order_count FROM backtest.run_manifest "
                "WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchone()
        assert run_row[0] == srid
        assert run_row[1] == result.content_hash
        assert run_row[2] == "LIMITED"  # P0 replay honesty
        assert man_row[0] == result.signal_count
        assert man_row[1] == manifest.order_count
    finally:
        _cleanup(srid)
