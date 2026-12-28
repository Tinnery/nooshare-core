r"""P1: backtest_run supports multi-security (universe) runs.

Revision ID: 0006_p1_backtest_universe
Revises: 0005_p0_strategy_backtest
Create Date: 2026-12-12

A P1 multi-security BacktestRun covers a Universe, not a single listing. This
additive, idempotent revision:
  - relaxes backtest.backtest_run.listing_id to nullable (P0 single-security runs
    still set it; P1 universe runs leave it NULL), and
  - adds universe_fingerprint TEXT + universe_size INTEGER.

No existing rows are altered or dropped (backtest.* is new in 0005 and holds no
production history). Idempotent guards keep it safe to apply out-of-band on
nooshare_dev, where the warehouse ledger has not been replayed.

Authorized-by: user (DEV DDL for backtest.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0006_p1_backtest_universe"
down_revision: Union[str, None] = "0005_p0_strategy_backtest"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE backtest.backtest_run ALTER COLUMN listing_id DROP NOT NULL")
    op.execute(
        "ALTER TABLE backtest.backtest_run ADD COLUMN IF NOT EXISTS universe_fingerprint TEXT"
    )
    op.execute(
        "ALTER TABLE backtest.backtest_run ADD COLUMN IF NOT EXISTS universe_size INTEGER"
    )


def downgrade() -> None:
    # backtest.* holds no production history in P0/P1; dropping the new columns is
    # safe. Re-imposing NOT NULL on listing_id would fail if any universe run row
    # exists, so it is intentionally not restored here.
    op.execute("ALTER TABLE backtest.backtest_run DROP COLUMN IF EXISTS universe_size")
    op.execute("ALTER TABLE backtest.backtest_run DROP COLUMN IF EXISTS universe_fingerprint")
