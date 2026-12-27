r"""strategy_run gains an explicit Universe Dataset reference.

Revision ID: 0014_run_universe_dataset
Revises: 0013_universe_dataset
Create Date: 2026-12-13

A StrategyRun's ``universe`` JSON already freezes the research-sample identity,
but a JSON blob cannot be joined, constrained or indexed. The new column makes
the dependency explicit and referentially checked:

  * NULL keeps every legacy static-universe run valid — the column is additive;
  * a UUID points at the published ``strategy_lab.universe_dataset`` row the run
    consumed, so "which runs used dataset X?" is a query, not a JSON scan;
  * the JSON stays in place. Backtest's SignalDatasetReader does not read it,
    but older consumers and the published history do, and dropping it would
    rewrite a contract to save a column.

The column is NOT part of an immutability trigger: published StrategyRuns are
already append-only by contract, and this revision only adds a reference that is
written once at insert time.

Additive and idempotent; safe to apply out-of-band on nooshare_dev.

Authorized-by: user (DEV DDL for strategy_lab.*; 2026-12-13, option (a))
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0014_run_universe_dataset"
down_revision: Union[str, None] = "0013_universe_dataset"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CONSTRAINT = "strategy_run_universe_dataset_fk"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE strategy_lab.strategy_run "
        "ADD COLUMN IF NOT EXISTS universe_dataset_id UUID"
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{_CONSTRAINT}'
                  AND conrelid = 'strategy_lab.strategy_run'::regclass
            ) THEN
                ALTER TABLE strategy_lab.strategy_run
                    ADD CONSTRAINT {_CONSTRAINT}
                    FOREIGN KEY (universe_dataset_id)
                    REFERENCES strategy_lab.universe_dataset(universe_dataset_id);
            END IF;
        END
        $$
        """
    )
    op.execute(
        "COMMENT ON COLUMN strategy_lab.strategy_run.universe_dataset_id IS "
        "'Published UniverseDataset consumed by this run. NULL for a legacy "
        "static-universe run; the full identity is also frozen in the universe "
        "JSON manifest.'"
    )


def downgrade() -> None:
    op.execute(
        f"ALTER TABLE strategy_lab.strategy_run "
        f"DROP CONSTRAINT IF EXISTS {_CONSTRAINT}"
    )
    op.execute(
        "ALTER TABLE strategy_lab.strategy_run "
        "DROP COLUMN IF EXISTS universe_dataset_id"
    )
