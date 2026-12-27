"""Allow Finance disclosure dates to be absent in source artifacts.

The Acquisition/Finance contract accepts reports without NOTICE_DATE and the
Finance ORM maps pub_date as optional. Revision 0020 initially declared the
three statement-table columns NOT NULL. This follow-up aligns physical DDL
without rewriting an already-applied migration.

Downgrade is fail-closed: it refuses to restore NOT NULL while any row still
has a missing publication date.

Revision ID: 0023_finance_nullable_pub_date
Revises: 0022_gbbq_pk_parity
"""
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0023_finance_nullable_pub_date"
down_revision: Union[str, None] = "0022_gbbq_pk_parity"
branch_labels = None
depends_on = None

_FINANCE_TABLES = ("balance_sheet", "income_statement", "cash_flow")


def upgrade() -> None:
    for table in _FINANCE_TABLES:
        op.alter_column(
            table,
            "pub_date",
            schema="finance",
            existing_type=sa.Date(),
            nullable=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables_with_nulls: list[str] = []
    for table in _FINANCE_TABLES:
        has_null = bind.execute(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM finance.{table} WHERE pub_date IS NULL)")
        ).scalar_one()
        if has_null:
            tables_with_nulls.append(table)

    if tables_with_nulls:
        joined = ", ".join(sorted(tables_with_nulls))
        raise RuntimeError(
            "Cannot downgrade finance pub_date nullable migration while rows "
            f"contain NULL publication dates: {joined}. Backfill those rows first."
        )

    for table in _FINANCE_TABLES:
        op.alter_column(
            table,
            "pub_date",
            schema="finance",
            existing_type=sa.Date(),
            nullable=False,
        )
