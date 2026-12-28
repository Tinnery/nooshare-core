r"""Signal Evaluation facts: research-only forward returns, separate run identity.

Revision ID: 0011_signal_evaluation
Revises: 0010_run_manifest_cascade
Create Date: 2026-12-12

Signal Evaluation is a distinct Backtest Host mode: it consumes an immutable
Signal Dataset and reports per-signal forward returns over explicit horizons. It
creates no cash, positions, orders, fills or equity, and it must not be stored as
a BacktestRun — so it gets its own run identity table.

  backtest.signal_evaluation_run       evaluation identity + explicit semantics
  backtest.signal_forward_return       one row per (signal, horizon), including
                                       honest non-observations
  backtest.signal_evaluation_summary   per-horizon statistics over that horizon's
                                       own valid sample, exclusions counted

Integrity: forward_return is non-NULL exactly when status = 'OK' (a not-matured
or bar-less observation stores NULL, never a fabricated 0), and summary
statistics are non-NULL exactly when sample_count > 0.

Published evaluations are immutable, like every other backtest fact: the
no_silent_overwrite trigger from revision 0008 is attached here too.

Additive and idempotent; safe to apply out-of-band on nooshare_dev.

Authorized-by: user (DEV DDL for backtest.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0011_signal_evaluation"
down_revision: Union[str, None] = "0010_run_manifest_cascade"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (
    "signal_evaluation_run",
    "signal_forward_return",
    "signal_evaluation_summary",
)

_CREATE = (
    """
    CREATE TABLE IF NOT EXISTS backtest.signal_evaluation_run (
        evaluation_run_id             TEXT PRIMARY KEY,
        strategy_run_id               TEXT NOT NULL,
        strategy_run_schema_version   TEXT NOT NULL,
        strategy_run_content_hash     TEXT NOT NULL,
        price_convention              TEXT NOT NULL,
        reference_basis               TEXT NOT NULL,
        horizons                      JSONB NOT NULL DEFAULT '[]'::jsonb,
        universe_tag                  TEXT,
        universe_size                 INTEGER,
        start_date                    DATE NOT NULL,
        end_date                      DATE NOT NULL,
        signal_count                  INTEGER NOT NULL DEFAULT 0,
        row_count                     INTEGER NOT NULL DEFAULT 0,
        replayability                 TEXT NOT NULL DEFAULT 'LIMITED',
        input_fingerprint             JSONB,
        created_at                    TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_signal_evaluation_run_strategy
        ON backtest.signal_evaluation_run(strategy_run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS backtest.signal_forward_return (
        evaluation_run_id   TEXT NOT NULL
            REFERENCES backtest.signal_evaluation_run(evaluation_run_id) ON DELETE CASCADE,
        signal_id           TEXT NOT NULL,
        horizon_days        INTEGER NOT NULL,
        listing_id          UUID NOT NULL,
        signal_date         DATE NOT NULL,
        signal_type         TEXT NOT NULL,
        status              TEXT NOT NULL,
        reference_date      DATE,
        reference_price     NUMERIC(28,8),
        observation_date    DATE,
        observation_price   NUMERIC(28,8),
        forward_return      NUMERIC(20,8),
        PRIMARY KEY (evaluation_run_id, signal_id, horizon_days),
        CONSTRAINT ck_signal_forward_return_status_domain
            CHECK (status IN ('OK', 'NOT_MATURED', 'NO_BAR', 'NO_REFERENCE')),
        CONSTRAINT ck_signal_forward_return_return_only_when_ok
            CHECK ((status = 'OK') = (forward_return IS NOT NULL)),
        CONSTRAINT ck_signal_forward_return_positive_horizon CHECK (horizon_days > 0)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_signal_forward_return_run
        ON backtest.signal_forward_return(evaluation_run_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_signal_forward_return_listing
        ON backtest.signal_forward_return(evaluation_run_id, listing_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS backtest.signal_evaluation_summary (
        evaluation_run_id   TEXT NOT NULL
            REFERENCES backtest.signal_evaluation_run(evaluation_run_id) ON DELETE CASCADE,
        horizon_days        INTEGER NOT NULL,
        sample_count        INTEGER NOT NULL DEFAULT 0,
        excluded_count      INTEGER NOT NULL DEFAULT 0,
        mean_return         NUMERIC(20,8),
        median_return       NUMERIC(20,8),
        win_rate            NUMERIC(20,8),
        min_return          NUMERIC(20,8),
        max_return          NUMERIC(20,8),
        exclusions          JSONB NOT NULL DEFAULT '{}'::jsonb,
        PRIMARY KEY (evaluation_run_id, horizon_days),
        CONSTRAINT ck_signal_evaluation_summary_non_negative_samples
            CHECK (sample_count >= 0),
        CONSTRAINT ck_signal_evaluation_summary_non_negative_exclusions
            CHECK (excluded_count >= 0),
        CONSTRAINT ck_signal_evaluation_summary_statistics_only_with_samples
            CHECK ((sample_count > 0) = (mean_return IS NOT NULL))
    )
    """,
)


def upgrade() -> None:
    for statement in _CREATE:
        op.execute(statement)
    for table in TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS no_silent_overwrite ON backtest.{table}")
        op.execute(
            f"CREATE TRIGGER no_silent_overwrite BEFORE UPDATE ON backtest.{table} "
            "FOR EACH ROW EXECUTE FUNCTION backtest.reject_run_mutation()"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS no_silent_overwrite ON backtest.{table}")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS backtest.{table} CASCADE")
