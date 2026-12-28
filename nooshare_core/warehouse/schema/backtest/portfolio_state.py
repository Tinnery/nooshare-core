"""backtest.cash_ledger / backtest.position_snapshot / backtest.equity_point.

Physical DDL authority: nooshare-warehouse. Logical owner: nooshare-backtest.

Account state as a sequence of facts, not just an ending balance:

  - ``cash_ledger`` is append-only per run and ordered by ``seq``; the run's cash
    must equal the sum of its entries, which is what makes the accounting
    reconcilable after the fact instead of only at the end.
  - ``position_snapshot`` is the per-trading-day holding state. ``price_stale``
    is explicit: a day without a valid Raw bar is marked at the last valid Raw
    close and says so, instead of pretending to be a live mark or falling back
    to cost basis.
  - ``equity_point`` is the per-trading-day mark-to-market identity
    cash + market value = total asset, plus nav and cumulative return.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base
from nooshare_core.warehouse.schema.backtest.types import LISTING_ID, MONEY, PRICE, RATIO, SHARES

LEDGER_KINDS = ("BUY", "SELL", "MARK", "CASH", "ADJUSTMENT")


class CashLedgerEntry(Base):
    """One cash movement; ``seq`` makes the sequence total-ordered per run."""

    __tablename__ = "cash_ledger"
    __table_args__ = (
        CheckConstraint(
            "kind in ('BUY', 'SELL', 'MARK', 'CASH', 'ADJUSTMENT')", name="kind_domain"
        ),
        CheckConstraint("seq >= 0", name="non_negative_seq"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Append-only cash movements of one BacktestRun.",
        },
    )

    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        primary_key=True,
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)

    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    listing_id: Mapped[uuid.UUID | None] = mapped_column(LISTING_ID)
    shares: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    cash_delta: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    balance_after: Mapped[Decimal | None] = mapped_column(MONEY)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    intraday_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PositionSnapshot(Base):
    """Per-trading-day holding state, with an explicit stale-mark flag."""

    __tablename__ = "position_snapshot"
    __table_args__ = (
        CheckConstraint("shares >= 0", name="non_negative_shares"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Daily position state; price_stale marks a non-live Raw mark.",
        },
    )

    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        primary_key=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    listing_id: Mapped[uuid.UUID] = mapped_column(LISTING_ID, primary_key=True)

    shares: Mapped[int] = mapped_column(SHARES, nullable=False)
    avg_cost: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    last_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False, default=0)
    market_value: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    price_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class EquityPoint(Base):
    """Per-trading-day portfolio mark: cash + market value = total asset."""

    __tablename__ = "equity_point"
    __table_args__ = (
        CheckConstraint("point_seq >= 0", name="non_negative_seq"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Daily mark-to-market points of one BacktestRun.",
        },
    )

    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        primary_key=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)

    point_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cash: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    market_value: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    total_asset: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    nav: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=0)
    cumulative_return: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=0)
