"""Canonical bar products (daily + intraday).

One row per (listing, trade_date) for daily, per
(listing, trade_date, interval, bar_start) for intraday. The natural key IS
the primary key — there is no surrogate row id, no version id, no run id.

There are deliberately NO state, version, lineage or write-time columns here:
no bar_version_id, no product_run_id, no revision_no / is_current /
record_status, no recorded_at / available_at. A row is inserted because the
bar exists; it is corrected by overwriting that (listing, date) row. If the
insert is bad, the insert should fail — not be recorded with a status.

Architecture (user decisions):
  2026-12-04  L1 source-observation tables collapsed into the canonical bar.
  2026-12-04  source lineage layer (source_dataset / source_security_identity /
              source_record_version) and versioning layer (market_product_run /
              market_product_run_input) deleted; bars carry only listing_id.
  2026-12-04  bar_version_id surrogate key and recorded_at / available_at
              write-time columns deleted; natural key becomes the PK.
  2026-12-04  volume_unit_code deleted by the same zero-reader ruling as
              currency_code; "shares" is now a table-level contract stated
              here, not a per-row label.

The two tables below are written out in full on purpose: column sets and
guards are mirrored by hand. Keep them in sync —
tests/test_bar_schema.py asserts the shared contract on both.

Volume unit contract (table level): canonical volume_quantity is always
in shares. If a source reports lots or other units, normalising to shares
is the ingestion's responsibility — there is no per-row unit label.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base

# --- numeric contracts -----------------------------------------------------
# Target precision proposal; must be confirmed against real Tong/Uni samples
# before any cutover of accepted history. PRICE/QUANTITY/AMOUNT kept distinct
# (a quantity is not an amount).
PRICE = Numeric(20, 8)
QUANTITY = Numeric(24, 6)
AMOUNT = Numeric(28, 8)

# --- shared guard expressions -----------------------------------------------
OHLC_CHECK = (
    "high_price >= low_price AND high_price >= open_price "
    "AND high_price >= close_price AND low_price <= open_price "
    "AND low_price <= close_price"
)


class DailyBar(Base):
    """Canonical daily bar: OHLCV for one listing on one trade date."""

    __tablename__ = "daily_bar"
    __table_args__ = (
        CheckConstraint(OHLC_CHECK, name="ohlc_ordering"),
        CheckConstraint(
            "volume_quantity IS NULL OR volume_quantity >= 0",
            name="volume_nonnegative",
        ),
        CheckConstraint(
            "turnover_amount IS NULL OR turnover_amount >= 0",
            name="amount_nonnegative",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": "Canonical daily bars; one row per (listing, trade_date).",
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{MARKET_SCHEMA}.listing.listing_id"),
        primary_key=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)

    open_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)

    # NULL means "not provided" — never a fabricated zero
    volume_quantity: Mapped[object | None] = mapped_column(QUANTITY)
    turnover_amount: Mapped[object | None] = mapped_column(AMOUNT)

    # daily-only: the source's own "prev close" field, NOT the previous
    # trading day's raw close — they differ on ex-rights dates.
    prev_close_price: Mapped[object | None] = mapped_column(PRICE)


class IntradayBar(Base):
    """Canonical intraday bar: OHLCV for one listing in one bar interval.

    interval_seconds carries 1m/5m/15m/30m/60m; no BarSeries master table
    (rejected for the first cut). bar_start_at/bar_end_at are timezone aware;
    trade_date is the venue-local trading date (Asia/Shanghai), not the UTC
    date. Session-boundary rules (no bar across the lunch break or between
    sessions, no fabricated bars for halted/missing minutes) are load-time
    validation rules — not columns.

    Column set and guards mirror DailyBar by hand; keep both in sync.
    """

    __tablename__ = "intraday_bar"
    __table_args__ = (
        CheckConstraint(OHLC_CHECK, name="ohlc_ordering"),
        CheckConstraint(
            "volume_quantity IS NULL OR volume_quantity >= 0",
            name="volume_nonnegative",
        ),
        CheckConstraint(
            "turnover_amount IS NULL OR turnover_amount >= 0",
            name="amount_nonnegative",
        ),
        CheckConstraint("interval_seconds > 0", name="interval_positive"),
        CheckConstraint("bar_end_at > bar_start_at", name="end_after_start"),
        Index(
            "ix_intraday_bar_listing_interval_start",
            "listing_id",
            "interval_seconds",
            "bar_start_at",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": "Canonical intraday bars; one row per (listing, date, interval, start).",
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{MARKET_SCHEMA}.listing.listing_id"),
        primary_key=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    interval_seconds: Mapped[int] = mapped_column(Integer, primary_key=True)
    bar_start_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True
    )
    bar_end_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    open_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)

    volume_quantity: Mapped[object | None] = mapped_column(QUANTITY)
    turnover_amount: Mapped[object | None] = mapped_column(AMOUNT)
