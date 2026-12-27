"""Add market.daily_bar_hfq (materialized HFQ daily bar product).

Revision ID: 0002_daily_bar_hfq
Revises: 0001_squash_current
Create Date: 2026-12-07

OHLC_hfq(d) = OHLC_raw(d) * adjustment_factor(d)
volume_quantity and turnover_amount are copied unchanged (not adjusted).
Natural key: (listing_id, trade_date). Only HFQ is materialized; QFQ is derived at read time.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_daily_bar_hfq"
down_revision: Union[str, None] = "0001_squash_current"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "daily_bar_hfq",
        # Primary key (natural key)
        # Columns
        sa.Column("listing_id", sa.UUID(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("adjustment_method", sa.Text(), nullable=False),
        sa.Column("open_price", sa.Numeric(precision=44, scale=20), nullable=False),
        sa.Column("high_price", sa.Numeric(precision=44, scale=20), nullable=False),
        sa.Column("low_price", sa.Numeric(precision=44, scale=20), nullable=False),
        sa.Column("close_price", sa.Numeric(precision=44, scale=20), nullable=False),
        sa.Column("volume_quantity", sa.Numeric(precision=24, scale=6), nullable=True),
        sa.Column("turnover_amount", sa.Numeric(precision=28, scale=8), nullable=True),
        # Constraints
        sa.PrimaryKeyConstraint("listing_id", "trade_date"),
        sa.CheckConstraint(
            "high_price >= low_price AND high_price >= open_price "
            "AND high_price >= close_price AND low_price <= open_price "
            "AND low_price <= close_price",
            name="ck_daily_bar_hfq_ohlc_ordering",
        ),
        sa.CheckConstraint(
            "volume_quantity IS NULL OR volume_quantity >= 0",
            name="ck_daily_bar_hfq_volume_nonnegative",
        ),
        sa.CheckConstraint(
            "turnover_amount IS NULL OR turnover_amount >= 0",
            name="ck_daily_bar_hfq_amount_nonnegative",
        ),
        sa.CheckConstraint(
            "adjustment_method = 'HFQ'",
            name="ck_daily_bar_hfq_adjustment_method_hfq",
        ),
        # Foreign keys
        sa.ForeignKeyConstraint(
            ["listing_id", "trade_date"],
            ["market.daily_bar.listing_id", "market.daily_bar.trade_date"],
            name="fk_daily_bar_hfq_daily_bar",
        ),
        sa.ForeignKeyConstraint(
            ["listing_id", "trade_date", "adjustment_method"],
            [
                "market.daily_adjustment_factor.listing_id",
                "market.daily_adjustment_factor.trade_date",
                "market.daily_adjustment_factor.adjustment_method",
            ],
            name="fk_daily_bar_hfq_adjustment_factor",
        ),
        schema="market",
        comment=(
            "Materialized HFQ daily bars. OHLC = raw OHLC * HFQ factor; "
            "volume/amount are original. Natural key (listing_id, trade_date)."
        ),
    )


def downgrade() -> None:
    op.drop_table("daily_bar_hfq", schema="market")
