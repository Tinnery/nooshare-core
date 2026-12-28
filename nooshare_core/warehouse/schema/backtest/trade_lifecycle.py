"""backtest.trade_lifecycle / backtest.exit_event.

Physical DDL authority: nooshare-warehouse. Logical owner: nooshare-backtest.

A Trade is one continuous holding lifecycle for one listing: from flat to
position, through partial adds and partial exits, back to flat. ``OPEN`` means
the run ended while shares were still held — it is never rewritten to CLOSED to
make a report look finished. ``UNRESOLVED`` means the event chain could not be
linked, which is reported rather than silently repaired.

An ExitEvent records one exit intention's lifecycle (pending / partial /
complete / abandoned) so a blocked exit (T+1, limit-down, suspension) stays
visible instead of disappearing.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base
from nooshare_core.warehouse.schema.backtest.types import LISTING_ID, MONEY, PRICE, RATIO, SHARES


class TradeLifecycle(Base):
    """One holding lifecycle: entry, partial exits, close or open-at-end."""

    __tablename__ = "trade_lifecycle"
    __table_args__ = (
        CheckConstraint(
            "status in ('OPEN', 'CLOSED', 'UNRESOLVED')", name="status_domain"
        ),
        CheckConstraint("entry_qty >= 0", name="non_negative_entry"),
        CheckConstraint("exit_qty >= 0", name="non_negative_exit"),
        CheckConstraint("open_qty >= 0", name="non_negative_open"),
        Index("ix_trade_lifecycle_run", "backtest_run_id"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Trade lifecycles of one BacktestRun; OPEN is a real end state.",
        },
    )

    trade_id: Mapped[str] = mapped_column(Text, primary_key=True)
    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        nullable=False,
    )
    listing_id: Mapped[uuid.UUID] = mapped_column(LISTING_ID, nullable=False)

    initial_signal_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    opened_date: Mapped[date] = mapped_column(Date, nullable=False)
    closed_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="OPEN")

    entry_qty: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    exit_qty: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    open_qty: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)

    avg_entry_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    avg_exit_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    gross_pnl: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    net_pnl: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    gross_return: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=0)
    net_return: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=0)
    total_cost: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)

    holding_days: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    exit_reason: Mapped[str] = mapped_column(Text, nullable=False, default="OPEN")


class ExitEvent(Base):
    """One exit intention and how it ended, including blocked exits."""

    __tablename__ = "exit_event"
    __table_args__ = (
        CheckConstraint(
            "status in ('pending', 'partial', 'complete', 'abandoned')",
            name="status_domain",
        ),
        Index("ix_exit_event_run", "backtest_run_id"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Exit intention lifecycle; abandoned/blocked exits stay visible.",
        },
    )

    exit_event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        nullable=False,
    )
    # A run can decide an exit before a Trade identity exists; the listing is
    # then resolved through trade_lifecycle by trade_id, never fabricated here.
    trade_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    listing_id: Mapped[uuid.UUID | None] = mapped_column(LISTING_ID)

    decision_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    reference_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    stop_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    take_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    trigger_type: Mapped[str] = mapped_column(Text, nullable=False, default="gap")
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
