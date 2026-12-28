"""backtest.backtest_run — BacktestRun identity (owner: nooshare-backtest).

One row per portfolio backtest run. Records the consumed StrategyRun identity
(StrategyRun ID + Schema Version + Content Hash) so the run is replayable to the
exact signal dataset it consumed. The relationship is NOT one-to-one: one
StrategyRun may be consumed by many BacktestRuns (design matrix.md §4).

No FK to strategy_lab.strategy_run is declared: Backtest is a read-only consumer
of Strategy's dataset and must not acquire a write-time dependency on the
strategy_lab schema. The StrategyRun identity is recorded by value.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Integer, Numeric, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base

MONEY = Numeric(28, 8)
RATIO = Numeric(20, 8)


class BacktestRun(Base):
    __tablename__ = "backtest_run"
    __table_args__ = (
        {"schema": BACKTEST_SCHEMA, "comment": "BacktestRun identity + consumed StrategyRun reference."},
    )

    backtest_run_id: Mapped[str] = mapped_column(Text, primary_key=True)

    # Consumed StrategyRun identity (by value, no cross-schema FK)
    strategy_run_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_run_schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_run_content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    plugin_artifact_hash: Mapped[str | None] = mapped_column(Text)
    strategy_repo_commit: Mapped[str | None] = mapped_column(Text)

    # P0 single-security runs set listing_id; P1 multi-security runs set
    # universe_fingerprint/universe_size and leave listing_id NULL.
    listing_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    universe_fingerprint: Mapped[str | None] = mapped_column(Text)
    universe_size: Mapped[int | None] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)

    initial_cash: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    final_cash: Mapped[Decimal | None] = mapped_column(MONEY)
    final_equity: Mapped[Decimal | None] = mapped_column(MONEY)
    total_return: Mapped[Decimal | None] = mapped_column(RATIO)

    market_data_fingerprint: Mapped[str | None] = mapped_column(Text)
    signal_dataset_fingerprint: Mapped[str | None] = mapped_column(Text)
    replayability: Mapped[str] = mapped_column(Text, nullable=False, default="LIMITED")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
