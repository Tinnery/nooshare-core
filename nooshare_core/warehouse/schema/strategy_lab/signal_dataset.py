"""strategy_lab.signal_dataset — immutable Signal Dataset (owner: nooshare-strategy).

One row per Signal, keyed within a StrategyRun. The dataset is append-only per
run and immutable once published: Backtest consumes it read-only and verifies
the StrategyRun identity + content hash before use. No UPDATE path exists for a
published run's signals; corrections produce a new StrategyRun.

listing_id carries the Marketdata Listing identity (UUID), never a bare stock
code (design matrix.md §4 / Signal Dataset contract). The content hash that
BacktestRun records is computed over (strategy_run_id, listing_id, signal_date,
signal_type, score, reason) in canonical (signal_date, listing_id, signal_type)
order — the SAME canonicalization nooshare-backtest applies at read time.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base


class SignalDatasetRow(Base):
    __tablename__ = "signal_dataset"
    __table_args__ = (
        CheckConstraint(
            "signal_type IN ('ENTRY', 'EXIT', 'HOLD')",
            name="signal_type_domain",
        ),
        Index("ix_signal_dataset_run_ordinal", "strategy_run_id", "ordinal"),
        Index("ix_signal_dataset_run_date_listing", "strategy_run_id", "signal_date", "listing_id"),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": "Immutable per-run Signal Dataset; append-only, consumed read-only by Backtest.",
        },
    )

    strategy_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{STRATEGY_LAB_SCHEMA}.strategy_run.strategy_run_id"),
        primary_key=True,
    )
    signal_id: Mapped[str] = mapped_column(Text, primary_key=True)

    listing_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    signal_date: Mapped[date] = mapped_column(Date, nullable=False)
    signal_type: Mapped[str] = mapped_column(Text, nullable=False)
    score: Mapped[object | None] = mapped_column(Numeric(20, 8))
    reason: Mapped[str | None] = mapped_column(Text)

    schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
