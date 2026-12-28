"""Signal Dataset gains an explicit daily selection snapshot.

Revision ID: 0015_signal_selection
Revises: 0014_run_universe_dataset
Create Date: 2026-12-14

Why this is a separate table, not a Signal action
-------------------------------------------------
A daily Top-N target set and an executable Signal are different facts. Encoding
the target set as HOLD rows would mix two meanings into one domain and still
leave "no row today" ambiguous for an empty selection. The day table records an
explicit decision day even when nothing was selected; the member table records
the ranked target set.

The existing ``strategy_lab.signal_dataset`` event rows and content-hash
canonicalization remain the executable-signal contract. New Strategy writers
publish schema ``p0.v2`` so Backtest can require the snapshot, while old
``p0.v1`` datasets stay readable with their original hash.

Additive and idempotent; safe to apply out-of-band on nooshare_dev.

Authorized-by: user (DEV DDL for strategy_lab.signal_selection*; 2026-12-14)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0015_signal_selection"
down_revision: Union[str, None] = "0014_run_universe_dataset"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_lab.signal_selection_day (
            strategy_run_id TEXT NOT NULL
                REFERENCES strategy_lab.strategy_run(strategy_run_id),
            signal_date DATE NOT NULL,
            selection_count INTEGER NOT NULL,
            CONSTRAINT signal_selection_day_pkey PRIMARY KEY (strategy_run_id, signal_date),
            CONSTRAINT selection_count_nonnegative CHECK (selection_count >= 0)
        )
        """
    )
    op.execute(
        """
        COMMENT ON TABLE strategy_lab.signal_selection_day IS
        'One row per decision day, including an explicit empty target set. Backtest reads this to distinguish empty selection from missing data.'
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_lab.signal_selection (
            strategy_run_id TEXT NOT NULL,
            signal_date DATE NOT NULL,
            listing_id UUID NOT NULL,
            rank INTEGER NOT NULL,
            score NUMERIC(20, 8),
            CONSTRAINT signal_selection_pkey
                PRIMARY KEY (strategy_run_id, signal_date, listing_id),
            CONSTRAINT fk_signal_selection_day
                FOREIGN KEY (strategy_run_id, signal_date)
                REFERENCES strategy_lab.signal_selection_day(strategy_run_id, signal_date),
            CONSTRAINT uq_signal_selection_run_date_rank
                UNIQUE (strategy_run_id, signal_date, rank),
            CONSTRAINT selection_rank_positive CHECK (rank >= 1)
        )
        """
    )
    op.execute(
        """
        COMMENT ON TABLE strategy_lab.signal_selection IS
        'Selected listing and rank for one decision day of a Signal Dataset.'
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS strategy_lab.signal_selection")
    op.execute("DROP TABLE IF EXISTS strategy_lab.signal_selection_day")
