"""enforce run identity: strategy_repo_commit_hash, plugin_artifact_sha256, contract_version NOT NULL

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-12

Blocker C closure: StrategyRun identity fields must be mandatory to ensure
every published run can be traced to exact source code and artifacts.
"""
from alembic import op

revision = "0007"
down_revision = "0006_p1_backtest_universe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # First, update any existing NULL rows to placeholder values
    # (In production, there should be no existing rows, but this is defensive)
    op.execute(
        """
        UPDATE strategy_lab.strategy_run
        SET strategy_repo_commit_hash = COALESCE(strategy_repo_commit_hash, 'unknown'),
            plugin_artifact_sha256 = COALESCE(plugin_artifact_sha256, 'unknown'),
            contract_version = COALESCE(contract_version, 'unknown')
        WHERE strategy_repo_commit_hash IS NULL
           OR plugin_artifact_sha256 IS NULL
           OR contract_version IS NULL
        """
    )
    
    # Now alter the columns to NOT NULL
    op.alter_column(
        "strategy_run",
        "strategy_repo_commit_hash",
        existing_type="text",
        nullable=False,
        schema="strategy_lab",
    )
    op.alter_column(
        "strategy_run",
        "plugin_artifact_sha256",
        existing_type="text",
        nullable=False,
        schema="strategy_lab",
    )
    op.alter_column(
        "strategy_run",
        "contract_version",
        existing_type="text",
        nullable=False,
        schema="strategy_lab",
    )


def downgrade() -> None:
    op.alter_column(
        "strategy_run",
        "strategy_repo_commit_hash",
        existing_type="text",
        nullable=True,
        schema="strategy_lab",
    )
    op.alter_column(
        "strategy_run",
        "plugin_artifact_sha256",
        existing_type="text",
        nullable=True,
        schema="strategy_lab",
    )
    op.alter_column(
        "strategy_run",
        "contract_version",
        existing_type="text",
        nullable=True,
        schema="strategy_lab",
    )
