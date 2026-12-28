"""P1 cross-repo multi-security E2E on real DEV market data.

3-stock universe (sz000001/000002/000004), HFQ, 2024 H1:
  Strategy universe plugin (via Backtest multi-listing public API) -> publish
  multi-listing Signal Dataset -> Backtest PgSignalDatasetReader (Preflight hash)
  -> PortfolioBacktestRunner -> persist backtest.* with universe identity.

Skips if nooshare_dev / the fixtures' HFQ data is unavailable. Teardown deletes
only this test's rows (additive; no existing research data touched).
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal

import pytest

psycopg = pytest.importorskip("psycopg")

from nooshare_core.backtest.historical_runtime.market_loader import load_dual_universe_clocks
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader, write_backtest_run
from nooshare_core.backtest.historical_runtime.portfolio_runner import PortfolioBacktestRunner
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunRequest,
    generate_signal_run,
)

DB_URL = os.environ.get("DATABASE_URL")
LISTINGS = [
    "9d37e328-02b7-413e-a80a-1216ebdfa3de",  # sz000001
    "a7710a26-f9e2-47e4-812b-e62f8849d738",  # sz000002
    "238b58cb-ebcb-4a36-ac23-0f64ed1fc853",  # sz000004
]
START, END = date(2024, 1, 2), date(2024, 6, 28)


def _pg_ready() -> bool:
    if not DB_URL:
        return False
    if DB_URL.rstrip("/").rsplit("/", 1)[-1] in {
        "nooshare_dev", "nooshare_stable", "nooshare", "postgres", "template1"
    }:
        return False
    try:
        with psycopg.connect(DB_URL, connect_timeout=3) as conn:
            for lid in LISTINGS:
                n = conn.execute(
                    "SELECT count(*) FROM market.daily_bar_hfq WHERE listing_id = %s "
                    "AND adjustment_method = 'HFQ' AND trade_date BETWEEN %s AND %s",
                    (uuid.UUID(lid), START, END),
                ).fetchone()[0]
                if int(n) < 60:
                    return False
            return True
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


pytestmark = pytest.mark.skipif(not _pg_ready(), reason="nooshare_dev or universe HFQ data unavailable")


def _cleanup(srid: str) -> None:
    with psycopg.connect(DB_URL) as conn:
        conn.execute(
            "DELETE FROM backtest.run_manifest WHERE backtest_run_id IN "
            "(SELECT backtest_run_id FROM backtest.backtest_run WHERE strategy_run_id = %s)",
            (srid,),
        )
        conn.execute("DELETE FROM backtest.backtest_run WHERE strategy_run_id = %s", (srid,))
        conn.execute("DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s", (srid,))
        conn.execute("DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s", (srid,))
        conn.commit()


def test_e2e_multi_security():
    universe = Universe.of(LISTINGS)
    srid = f"e2e-multi-{uuid.uuid4().hex[:10]}"
    try:
        result = generate_signal_run(
            SignalRunRequest(
                thesis_id="sma-cross",
                universe=universe,
                start_date=START,
                end_date=END,
                db_url=DB_URL,
                st_policy="st-policy-v2:include-control",
                params={"short_window": 5, "long_window": 20},
                strategy_run_id=srid,
                strategy_repo_commit_hash="test-commit-hash",
                plugin_artifact_sha256="test-plugin-sha256",
                contract_version=PLUGIN_CONTRACT_VERSION,
            )
        )
        assert result.identity_verification == "UNVERIFIED"  # placeholders, not evidence
        assert result.plan.universe_content_hash == universe.content_hash()
        assert result.signal_count >= 1
        assert set(result.listing_ids) <= set(LISTINGS)
        assert result.row_count == result.signal_count

        reader = PgSignalDatasetReader(DB_URL)
        ref = reader.read_strategy_run_ref(srid)
        dataset = reader.read(srid)  # Preflight hash verification
        assert dataset.content_hash() == result.content_hash
        assert dataset.row_count == result.signal_count

        research, raw = load_dual_universe_clocks(DB_URL, universe, START, END)
        btrid = f"bt-multi-{uuid.uuid4().hex[:10]}"
        runner = PortfolioBacktestRunner(
            research, universe, Decimal(1000000), btrid, raw_execution_clock=raw
        )
        manifest = runner.run(dataset, START, END, strategy_run_ref=ref)
        write_backtest_run(DB_URL, runner.build_backtest_run(manifest), manifest)

        assert manifest.listing_id is None
        assert manifest.universe_size == 3
        assert manifest.universe_tag == universe.tag()
        assert manifest.backtest_run_id != srid

        with psycopg.connect(DB_URL) as conn:
            row = conn.execute(
                "SELECT strategy_run_id, strategy_run_content_hash, universe_fingerprint, "
                "universe_size, listing_id FROM backtest.backtest_run WHERE backtest_run_id = %s",
                (btrid,),
            ).fetchone()
        assert row[0] == srid
        assert row[1] == result.content_hash
        assert row[2] == universe.tag()
        assert row[3] == 3
        assert row[4] is None  # multi-security run has no single listing_id
    finally:
        _cleanup(srid)
