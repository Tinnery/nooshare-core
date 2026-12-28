"""Materialized HFQ daily bar product.

OHLC_hfq(d) = OHLC_raw(d) * adjustment_factor(d)
volume_quantity and turnover_amount are copied unchanged (not adjusted).

Natural key: (listing_id, trade_date). No version, no state, no write-time.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKeyConstraint, Numeric, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base

# Product precision: PRICE(20,8) * FACTOR(24,12) = (44,20)
HFQ_PRICE = Numeric(44, 20)
HFQ_QUANTITY = Numeric(24, 6)
HFQ_AMOUNT = Numeric(28, 8)

OHLC_CHECK = (
    "high_price >= low_price AND high_price >= open_price "
    "AND high_price >= close_price AND low_price <= open_price "
    "AND low_price <= close_price"
)


class DailyBarHFQ(Base):
    """Materialized HFQ daily bar.

    P_hfq(d) = P_raw(d) * factor(d). Volume/amount are original (not adjusted).
    """

    __tablename__ = "daily_bar_hfq"
    __table_args__ = (
        CheckConstraint(OHLC_CHECK, name="ck_daily_bar_hfq_ohlc_ordering"),
        CheckConstraint(
            "volume_quantity IS NULL OR volume_quantity >= 0",
            name="ck_daily_bar_hfq_volume_nonnegative",
        ),
        CheckConstraint(
            "turnover_amount IS NULL OR turnover_amount >= 0",
            name="ck_daily_bar_hfq_amount_nonnegative",
        ),
        CheckConstraint(
            "adjustment_method = 'HFQ'",
            name="ck_daily_bar_hfq_adjustment_method_hfq",
        ),
        ForeignKeyConstraint(
            ["listing_id", "trade_date"],
            [f"{MARKET_SCHEMA}.daily_bar.listing_id", f"{MARKET_SCHEMA}.daily_bar.trade_date"],
            name="fk_daily_bar_hfq_daily_bar",
        ),
        ForeignKeyConstraint(
            ["listing_id", "trade_date", "adjustment_method"],
            [
                f"{MARKET_SCHEMA}.daily_adjustment_factor.listing_id",
                f"{MARKET_SCHEMA}.daily_adjustment_factor.trade_date",
                f"{MARKET_SCHEMA}.daily_adjustment_factor.adjustment_method",
            ],
            name="fk_daily_bar_hfq_adjustment_factor",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Materialized HFQ daily bars. OHLC = raw OHLC * HFQ factor; "
                "volume/amount are original. Natural key (listing_id, trade_date)."
            ),
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    adjustment_method: Mapped[str] = mapped_column(Text, nullable=False)

    open_price: Mapped[Decimal] = mapped_column(HFQ_PRICE, nullable=False)
    high_price: Mapped[Decimal] = mapped_column(HFQ_PRICE, nullable=False)
    low_price: Mapped[Decimal] = mapped_column(HFQ_PRICE, nullable=False)
    close_price: Mapped[Decimal] = mapped_column(HFQ_PRICE, nullable=False)

    volume_quantity: Mapped[object | None] = mapped_column(HFQ_QUANTITY)
    turnover_amount: Mapped[object | None] = mapped_column(HFQ_AMOUNT)
