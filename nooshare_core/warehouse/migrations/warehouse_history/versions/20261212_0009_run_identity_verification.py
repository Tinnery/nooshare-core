r"""strategy_run identity verification: 'unknown' can never claim to be verified.

Revision ID: 0009_run_identity_verification
Revises: 0008_backtest_execution_facts
Create Date: 2026-12-12

Revision 0007 made strategy_repo_commit_hash / plugin_artifact_sha256 /
contract_version NOT NULL and backfilled missing values with the literal
'unknown'. That closes a nullability gap but creates a credibility gap: a row
with placeholder identity looks structurally identical to a row whose provenance
was really established.

This revision separates *presence* from *verification* without rewriting history:

  - adds identity_verification TEXT NOT NULL DEFAULT 'UNVERIFIED'
    ('VERIFIED' | 'UNVERIFIED');
  - a DB CHECK rejects VERIFIED unless the artifact digest is 64 lowercase hex
    chars, the commit hash is 7..40 hex chars and contract_version is not the
    placeholder — so 'unknown' can never be laundered into a traced identity;
  - every existing row stays UNVERIFIED (no row is retroactively claimed as
    verified, and nothing is deleted or rewritten beyond the new default).

New StrategyRuns may be written as VERIFIED only by a path that actually
built the artifact and computed its digest.

Additive and idempotent: safe to apply out-of-band on nooshare_dev, where the
warehouse ledger has not been replayed.

Authorized-by: user (DEV DDL for strategy_lab.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0009_run_identity_verification"
down_revision: Union[str, None] = "0008_backtest_execution_facts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DOMAIN_CONSTRAINT = "ck_strategy_run_identity_verification_domain"
_VERIFIED_CONSTRAINT = "ck_strategy_run_verified_identity_is_real"

_VERIFIED_RULE = (
    "identity_verification <> 'VERIFIED' OR ("
    "plugin_artifact_sha256 ~ '^[0-9a-f]{64}$' "
    "AND strategy_repo_commit_hash ~ '^[0-9a-f]{7,40}$' "
    "AND contract_version <> 'unknown')"
)


def _add_constraint(name: str, expression: str) -> None:
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{name}'
                  AND conrelid = 'strategy_lab.strategy_run'::regclass
            ) THEN
                ALTER TABLE strategy_lab.strategy_run
                    ADD CONSTRAINT {name} CHECK ({expression});
            END IF;
        END
        $do$
        """
    )


def upgrade() -> None:
    op.execute(
        "ALTER TABLE strategy_lab.strategy_run "
        "ADD COLUMN IF NOT EXISTS identity_verification TEXT NOT NULL DEFAULT 'UNVERIFIED'"
    )
    # Historical rows keep the honest default; a placeholder identity is not
    # upgraded to VERIFIED by this migration.
    op.execute(
        "UPDATE strategy_lab.strategy_run SET identity_verification = 'UNVERIFIED' "
        "WHERE identity_verification IS NULL"
    )
    _add_constraint(
        _DOMAIN_CONSTRAINT, "identity_verification IN ('VERIFIED', 'UNVERIFIED')"
    )
    _add_constraint(_VERIFIED_CONSTRAINT, _VERIFIED_RULE)


def downgrade() -> None:
    op.execute(
        f"ALTER TABLE strategy_lab.strategy_run DROP CONSTRAINT IF EXISTS {_VERIFIED_CONSTRAINT}"
    )
    op.execute(
        f"ALTER TABLE strategy_lab.strategy_run DROP CONSTRAINT IF EXISTS {_DOMAIN_CONSTRAINT}"
    )
    op.execute(
        "ALTER TABLE strategy_lab.strategy_run DROP COLUMN IF EXISTS identity_verification"
    )
