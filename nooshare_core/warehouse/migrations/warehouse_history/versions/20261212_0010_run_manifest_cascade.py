r"""run_manifest follows its BacktestRun: ON DELETE CASCADE.

Revision ID: 0010_run_manifest_cascade
Revises: 0009_run_identity_verification
Create Date: 2026-12-12

Revision 0005 created backtest.run_manifest with a plain foreign key to
backtest.backtest_run, while revision 0008 gave every new fact table
ON DELETE CASCADE. A BacktestRun and its manifest are one aggregate: the manifest
is the run's evidence bundle and has no meaning without it. Leaving the old
behaviour meant a run could not be removed without first deleting its manifest by
hand, which is exactly the kind of half-deleted state this schema should make
impossible.

This aligns run_manifest with the other fact tables. It does not weaken
immutability: UPDATE is still rejected by the no_silent_overwrite trigger, and
DELETE of a published run remains an operation-authorization matter
(workenv policies/pro-host.md §5.1), not a schema-level one.

Idempotent and additive; safe to apply out-of-band on nooshare_dev.

Authorized-by: user (DEV DDL for backtest.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0010_run_manifest_cascade"
down_revision: Union[str, None] = "0009_run_identity_verification"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CONSTRAINT = "fk_run_manifest_backtest_run_id_backtest_run"


def upgrade() -> None:
    op.execute(
        f"ALTER TABLE backtest.run_manifest DROP CONSTRAINT IF EXISTS {CONSTRAINT}"
    )
    op.execute(
        f"ALTER TABLE backtest.run_manifest ADD CONSTRAINT {CONSTRAINT} "
        "FOREIGN KEY (backtest_run_id) "
        "REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE"
    )


def downgrade() -> None:
    op.execute(
        f"ALTER TABLE backtest.run_manifest DROP CONSTRAINT IF EXISTS {CONSTRAINT}"
    )
    op.execute(
        f"ALTER TABLE backtest.run_manifest ADD CONSTRAINT {CONSTRAINT} "
        "FOREIGN KEY (backtest_run_id) "
        "REFERENCES backtest.backtest_run(backtest_run_id)"
    )
