"""Store immutable CPO event-evaluation denominator and statistics on Signal Evaluation runs.

Revision ID: 0020_cpo_event_evaluation
Revises: 0019_ju_schema
Create Date: 2026-12-24

The raw event ledger remains in immutable strategy_lab.strategy_run.result_summary.
Backtest stores only its source identity/hash and aggregated event-type × horizon
statistics, separate from signal_forward_return and all Portfolio facts.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0020_cpo_event_evaluation"
down_revision: Union[str, None] = "0019_ju_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "ADD COLUMN IF NOT EXISTS event_evaluation JSONB"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE backtest.signal_evaluation_run "
        "DROP COLUMN IF EXISTS event_evaluation"
    )
