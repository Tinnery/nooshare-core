"""Finance schema ORM parity.

0020 captured the legacy nooshare_dev production shapes for the research-source
schemas. The shipped nooshare_warehouse ORM models for finance.* define a
superset (all additions nullable numerics). This revision adds the ORM-only
columns so a fresh install matches the distribution contract exactly.
Follow-up instead of editing 0020: applied revisions are immutable.

Revision ID: 0021_finance_orm_parity
Revises: 0020_research_sources
"""
from typing import Union

from alembic import op

revision: str = '0021_finance_orm_parity'
down_revision: Union[str, None] = '0020_research_sources'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE finance.balance_sheet ADD COLUMN IF NOT EXISTS current_assets numeric")
    op.execute("ALTER TABLE finance.balance_sheet ADD COLUMN IF NOT EXISTS cash_and_equivalents numeric")
    op.execute("ALTER TABLE finance.balance_sheet ADD COLUMN IF NOT EXISTS current_liabilities numeric")
    op.execute("ALTER TABLE finance.balance_sheet ADD COLUMN IF NOT EXISTS long_term_liabilities numeric")
    op.execute("ALTER TABLE finance.cash_flow ADD COLUMN IF NOT EXISTS cash_equivalents_end numeric")
    op.execute("ALTER TABLE finance.income_statement ADD COLUMN IF NOT EXISTS operating_revenue numeric")
    op.execute("ALTER TABLE finance.income_statement ADD COLUMN IF NOT EXISTS operating_expense numeric")
    op.execute("ALTER TABLE finance.income_statement ADD COLUMN IF NOT EXISTS gross_profit numeric")


def downgrade() -> None:
    op.execute("ALTER TABLE finance.income_statement DROP COLUMN IF EXISTS gross_profit")
    op.execute("ALTER TABLE finance.income_statement DROP COLUMN IF EXISTS operating_expense")
    op.execute("ALTER TABLE finance.income_statement DROP COLUMN IF EXISTS operating_revenue")
    op.execute("ALTER TABLE finance.cash_flow DROP COLUMN IF EXISTS cash_equivalents_end")
    op.execute("ALTER TABLE finance.balance_sheet DROP COLUMN IF EXISTS long_term_liabilities")
    op.execute("ALTER TABLE finance.balance_sheet DROP COLUMN IF EXISTS current_liabilities")
    op.execute("ALTER TABLE finance.balance_sheet DROP COLUMN IF EXISTS cash_and_equivalents")
    op.execute("ALTER TABLE finance.balance_sheet DROP COLUMN IF EXISTS current_assets")
