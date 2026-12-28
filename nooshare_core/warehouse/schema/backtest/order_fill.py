"""backtest.order_event / backtest.fill_event / backtest.trade_fill_allocation.

Physical DDL authority: nooshare-warehouse. Logical owner: nooshare-backtest.

These are the order and execution facts of a Portfolio Backtest. They exist so a
reader (Studio, validation, audit) can reconstruct *why* a run produced its
numbers instead of trusting a summary:

  - every Fill references an existing Order and never exceeds its remaining qty;
  - requested vs filled shares are separate columns, so partial fills and
    rejections stay distinguishable (a rejected order is a row, not an absence);
  - allocations tie a Fill to the Trade lifecycle it entered or exited.

Identity: order_id / fill_id are the deterministic UUID5 event ids minted by the
canonical kernel, so a re-execution of the same run produces the same keys.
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
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base
from nooshare_core.warehouse.schema.backtest.types import LISTING_ID, MONEY, PRICE, RATIO, SHARES

ORDER_SIDES = ("BUY", "SELL")
ORDER_STATUSES = (
    "PENDING",
    "FILLED",
    "PARTIALLY_FILLED",
    "REJECTED",
    "SKIPPED",
    "CANCELLED",
)


class OrderEvent(Base):
    """One order's final state within a BacktestRun (requested vs filled)."""

    __tablename__ = "order_event"
    __table_args__ = (
        CheckConstraint("side in ('BUY', 'SELL')", name="side_domain"),
        CheckConstraint(
            "status in ('PENDING', 'FILLED', 'PARTIALLY_FILLED', 'REJECTED', "
            "'SKIPPED', 'CANCELLED')",
            name="status_domain",
        ),
        CheckConstraint("filled_shares <= requested_shares", name="no_overfill"),
        CheckConstraint("requested_shares >= 0", name="non_negative_request"),
        Index("ix_order_event_run", "backtest_run_id"),
        Index("ix_order_event_run_date", "backtest_run_id", "execution_date"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Canonical-kernel order facts for one BacktestRun.",
        },
    )

    order_id: Mapped[str] = mapped_column(Text, primary_key=True)
    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        nullable=False,
    )
    listing_id: Mapped[uuid.UUID] = mapped_column(LISTING_ID, nullable=False)

    side: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    requested_shares: Mapped[int] = mapped_column(SHARES, nullable=False)
    filled_shares: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    target_weight: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=0)

    decision_date: Mapped[date] = mapped_column(Date, nullable=False)
    execution_date: Mapped[date] = mapped_column(Date, nullable=False)

    signal_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    trade_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    exit_event_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    trigger_type: Mapped[str] = mapped_column(Text, nullable=False, default="")
    trigger_price: Mapped[Decimal | None] = mapped_column(PRICE)
    intraday_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class FillEvent(Base):
    """One actual execution: price and every cost component separately."""

    __tablename__ = "fill_event"
    __table_args__ = (
        CheckConstraint("side in ('BUY', 'SELL')", name="side_domain"),
        CheckConstraint("shares > 0", name="positive_shares"),
        Index("ix_fill_event_run", "backtest_run_id"),
        Index("ix_fill_event_order", "order_id"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Canonical-kernel fill facts; one Fill always belongs to one Order.",
        },
    )

    fill_id: Mapped[str] = mapped_column(Text, primary_key=True)
    order_id: Mapped[str] = mapped_column(
        Text, ForeignKey(f"{BACKTEST_SCHEMA}.order_event.order_id"), nullable=False
    )
    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        nullable=False,
    )
    listing_id: Mapped[uuid.UUID] = mapped_column(LISTING_ID, nullable=False)

    side: Mapped[str] = mapped_column(Text, nullable=False)
    shares: Mapped[int] = mapped_column(SHARES, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)

    commission: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    stamp_duty: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    transfer_fee: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    slippage: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    net_cash: Mapped[Decimal] = mapped_column(MONEY, nullable=False)

    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    fill_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    trade_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    exit_event_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    intraday_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TradeFillAllocation(Base):
    """How one Fill entered or exited one Trade lifecycle."""

    __tablename__ = "trade_fill_allocation"
    __table_args__ = (
        CheckConstraint("allocation_role in ('ENTRY', 'EXIT')", name="role_domain"),
        CheckConstraint("allocated_qty >= 0", name="non_negative_allocation"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Fill -> Trade lifecycle allocation (ENTRY / EXIT).",
        },
    )

    trade_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.trade_lifecycle.trade_id"),
        primary_key=True,
    )
    fill_id: Mapped[str] = mapped_column(
        Text, ForeignKey(f"{BACKTEST_SCHEMA}.fill_event.fill_id"), primary_key=True
    )
    allocation_role: Mapped[str] = mapped_column(Text, primary_key=True)
    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        nullable=False,
    )
    allocated_qty: Mapped[int] = mapped_column(SHARES, nullable=False)
