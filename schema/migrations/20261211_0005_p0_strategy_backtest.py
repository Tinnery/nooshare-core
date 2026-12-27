r"""P0 quant-research tables: strategy_lab.{strategy_run,signal_dataset} + backtest.{backtest_run,run_manifest}

Revision ID: 0005_p0_strategy_backtest
Revises: 0002_daily_bar_hfq
Create Date: 2026-12-11

This revision follows the authorized Market baseline (0001 + 0002). The
finance/capital/cninfo revisions historically numbered 0003/0004 are deliberately
not part of this migration graph: those Schemas are outside Warehouse DDL
authority. Fresh disposable databases therefore replay only authorized DDL.

Logical ownership (design matrix.md §4): strategy_lab.* -> nooshare-strategy,
backtest.* -> nooshare-backtest. Physical DDL authority: nooshare-warehouse
(user ruling 2026-12-10; handover confirmed complete 2026-12-11).

These four tables do not exist on nooshare_dev as of 2026-12-11 (verified:
backtest schema absent; strategy_lab has only legacy tables). No existing data
is modified or dropped. downgrade drops ONLY these new objects (backtest schema
is new; strategy_lab schema pre-exists and is NOT dropped).

Authorized-by: user (DEV DDL for strategy_lab.signal_dataset + backtest.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0005_p0_strategy_backtest"
down_revision: Union[str, None] = "0002_daily_bar_hfq"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- strategy_lab: StrategyRun identity + immutable Signal Dataset ---
    op.execute("CREATE SCHEMA IF NOT EXISTS strategy_lab")
    op.execute("""
        CREATE TABLE IF NOT EXISTS strategy_lab.strategy_run (
            strategy_run_id TEXT NOT NULL,
            experiment_id TEXT,
            variant_id TEXT,
            plugin_id TEXT NOT NULL,
            plugin_version TEXT NOT NULL,
            strategy_repo_commit_hash TEXT,
            plugin_artifact_sha256 TEXT,
            contract_version TEXT,
            params JSONB NOT NULL DEFAULT '{}'::jsonb,
            param_schema_version TEXT,
            random_seed BIGINT,
            universe JSONB,
            decision_cadence TEXT,
            resolution TEXT,
            price_convention TEXT,
            backtest_runtime_version TEXT,
            input_fingerprints JSONB NOT NULL DEFAULT '[]'::jsonb,
            signal_dataset_schema_version TEXT NOT NULL,
            signal_dataset_content_hash TEXT NOT NULL,
            signal_dataset_row_count INTEGER NOT NULL,
            signal_dataset_ordering TEXT,
            status TEXT NOT NULL DEFAULT 'RUNNING',
            failure_reason TEXT,
            result_summary JSONB,
            started_at TIMESTAMPTZ NOT NULL,
            finished_at TIMESTAMPTZ,
            CONSTRAINT pk_strategy_run PRIMARY KEY (strategy_run_id)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS strategy_lab.signal_dataset (
            strategy_run_id TEXT NOT NULL,
            signal_id TEXT NOT NULL,
            listing_id UUID NOT NULL,
            signal_date DATE NOT NULL,
            signal_type TEXT NOT NULL,
            score NUMERIC(20,8),
            reason TEXT,
            schema_version TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT pk_signal_dataset PRIMARY KEY (strategy_run_id, signal_id),
            CONSTRAINT fk_signal_dataset_strategy_run_id_strategy_run
                FOREIGN KEY (strategy_run_id)
                REFERENCES strategy_lab.strategy_run (strategy_run_id),
            CONSTRAINT ck_signal_dataset_signal_type_domain
                CHECK (signal_type IN ('ENTRY', 'EXIT', 'HOLD'))
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_signal_dataset_run_ordinal "
        "ON strategy_lab.signal_dataset (strategy_run_id, ordinal)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_signal_dataset_run_date_listing "
        "ON strategy_lab.signal_dataset (strategy_run_id, signal_date, listing_id)"
    )

    # --- backtest: BacktestRun identity + frozen RunManifest ---
    op.execute("CREATE SCHEMA IF NOT EXISTS backtest")
    op.execute("""
        CREATE TABLE IF NOT EXISTS backtest.backtest_run (
            backtest_run_id TEXT NOT NULL,
            strategy_run_id TEXT NOT NULL,
            strategy_run_schema_version TEXT NOT NULL,
            strategy_run_content_hash TEXT NOT NULL,
            plugin_artifact_hash TEXT,
            strategy_repo_commit TEXT,
            listing_id UUID NOT NULL,
            start_date DATE NOT NULL,
            end_date DATE NOT NULL,
            initial_cash NUMERIC(28,8) NOT NULL,
            final_cash NUMERIC(28,8),
            final_equity NUMERIC(28,8),
            total_return NUMERIC(20,8),
            market_data_fingerprint TEXT,
            signal_dataset_fingerprint TEXT,
            replayability TEXT NOT NULL DEFAULT 'LIMITED',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT pk_backtest_run PRIMARY KEY (backtest_run_id)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS backtest.run_manifest (
            backtest_run_id TEXT NOT NULL,
            manifest JSONB NOT NULL,
            input_fingerprints JSONB NOT NULL DEFAULT '[]'::jsonb,
            signal_count INTEGER NOT NULL DEFAULT 0,
            order_count INTEGER NOT NULL DEFAULT 0,
            fill_count INTEGER NOT NULL DEFAULT 0,
            rejected_count INTEGER NOT NULL DEFAULT 0,
            finished_at TIMESTAMPTZ,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT pk_run_manifest PRIMARY KEY (backtest_run_id),
            CONSTRAINT fk_run_manifest_backtest_run_id_backtest_run
                FOREIGN KEY (backtest_run_id)
                REFERENCES backtest.backtest_run (backtest_run_id)
        )
    """)


def downgrade() -> None:
    # Drop only the new P0 objects. strategy_lab schema pre-exists (legacy
    # tables) and is NOT dropped; backtest schema is new and is dropped.
    op.execute("DROP TABLE IF EXISTS backtest.run_manifest")
    op.execute("DROP TABLE IF EXISTS backtest.backtest_run")
    op.execute("DROP SCHEMA IF EXISTS backtest")
    op.execute("DROP TABLE IF EXISTS strategy_lab.signal_dataset")
    op.execute("DROP TABLE IF EXISTS strategy_lab.strategy_run")
