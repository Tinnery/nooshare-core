r"""signal_evaluation_run gains a result content hash.

Revision ID: 0012_evaluation_content_hash
Revises: 0011_signal_evaluation
Create Date: 2026-12-12

Backtest runs are published insert-only: identical content is reported as a
duplicate, conflicting content is rejected. Signal Evaluation needs the same
decision procedure, which requires a deterministic digest of what was published.

Additive and idempotent; safe to apply out-of-band on nooshare_dev.

Authorized-by: user (DEV DDL for backtest.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0012_evaluation_content_hash"
down_revision: Union[str, None] = "0011_signal_evaluation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "ADD COLUMN IF NOT EXISTS result_content_hash TEXT"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "DROP COLUMN IF EXISTS result_content_hash"
    )
