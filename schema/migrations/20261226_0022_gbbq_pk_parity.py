"""tong gbbq family primary-key parity with production.

nooshare_dev evolved beyond the 0016 freeze: gbbq's PK gained
record_ordinal (same-day multiple events are legitimate records) and
gbbq_quarantine's PK gained date + record_ordinal. The pinned monorepo
ingestion producer (internal/sink/pg.go) already emits record_ordinal via
plain INSERT, so the narrower frozen PK would reject legitimate
production rows. Adopting the production PK is both data parity and
producer compatibility. Owner directive 2026-12-26 (production backfill).

Revision ID: 0022_gbbq_pk_parity
Revises: 0021_finance_orm_parity
"""
from typing import Union

from alembic import op

revision: str = '0022_gbbq_pk_parity'
down_revision: Union[str, None] = '0021_finance_orm_parity'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE tong.gbbq ALTER COLUMN record_ordinal SET NOT NULL")
    op.drop_constraint('pk_gbbq', 'gbbq', schema='tong', type_='primary')
    op.create_primary_key(
        'pk_gbbq', 'gbbq',
        ['symbol', 'date', 'category', 'source', 'record_ordinal'],
        schema='tong',
    )
    op.execute("ALTER TABLE tong.gbbq_quarantine ALTER COLUMN record_ordinal SET NOT NULL")
    op.execute("ALTER TABLE tong.gbbq_quarantine ALTER COLUMN date SET NOT NULL")
    op.drop_constraint('pk_gbbq_quarantine', 'gbbq_quarantine', schema='tong', type_='primary')
    op.create_primary_key(
        'pk_gbbq_quarantine', 'gbbq_quarantine',
        ['stock_code', 'date', 'category', 'reason', 'record_ordinal'],
        schema='tong',
    )


def downgrade() -> None:
    op.drop_constraint('pk_gbbq_quarantine', 'gbbq_quarantine', schema='tong', type_='primary')
    op.create_primary_key(
        'pk_gbbq_quarantine', 'gbbq_quarantine',
        ['reason', 'stock_code', 'category'],
        schema='tong',
    )
    op.execute("ALTER TABLE tong.gbbq_quarantine ALTER COLUMN date DROP NOT NULL")
    op.execute("ALTER TABLE tong.gbbq_quarantine ALTER COLUMN record_ordinal DROP NOT NULL")
    op.drop_constraint('pk_gbbq', 'gbbq', schema='tong', type_='primary')
    op.create_primary_key(
        'pk_gbbq', 'gbbq',
        ['symbol', 'date', 'category', 'source'],
        schema='tong',
    )
    op.execute("ALTER TABLE tong.gbbq ALTER COLUMN record_ordinal DROP NOT NULL")
