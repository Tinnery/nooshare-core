"""Signal Evaluation records cohort and observation windows separately.

Revision ID: 0018_eval_window
Revises: 0017_exp_variant_defs
Create Date: 2026-12-17

``backtest.signal_evaluation_run.start_date`` / ``end_date`` are the inclusive
Signal Cohort Window (the signal_date filter). The Observation Window is the
loaded official trading calendar used for forward returns and may extend past
the cohort end. These two columns record it independently.

Additive and idempotent. Existing rows remain NULL because their old end_date
recorded the loaded window, not a cohort end.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0018_eval_window"
down_revision: Union[str, None] = "0017_exp_variant_defs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "ADD COLUMN IF NOT EXISTS observation_start_date DATE"
    )
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "ADD COLUMN IF NOT EXISTS observation_end_date DATE"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "DROP COLUMN IF EXISTS observation_end_date"
    )
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "DROP COLUMN IF EXISTS observation_start_date"
    )
