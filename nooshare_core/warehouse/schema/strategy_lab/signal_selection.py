"""strategy_lab.signal_selection_day / signal_selection — daily Top-N target set.

The Signal Dataset has two distinct concepts and they must not be inferred from
each other:

  * a decision-day target set: every selected listing and its rank, including an
    empty set explicitly represented by a signal_selection_day row;
  * executable Signal events (ENTRY / EXIT) attached to changes of that set.

Backtest consumes the target set for allocation and must never treat "no signal
row today" as either hold or exit. Signal events remain immutable audit records.

The day table makes an empty selection explicit. The member table stores one row
per selected listing; rank is unique within a day. Physical DDL authority is
nooshare-warehouse; logical ownership is nooshare-strategy.
"""

import uuid
from datetime import date

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base


class SignalSelectionDay(Base):
    __tablename__ = "signal_selection_day"
    __table_args__ = (
        CheckConstraint("selection_count >= 0", name="selection_count_nonnegative"),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": (
                "One row per decision day, including an explicit empty target set. "
                "Backtest reads this to distinguish empty selection from missing data."
            ),
        },
    )

    strategy_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{STRATEGY_LAB_SCHEMA}.strategy_run.strategy_run_id"),
        primary_key=True,
    )
    signal_date: Mapped[date] = mapped_column(Date, primary_key=True)
    selection_count: Mapped[int] = mapped_column(Integer, nullable=False)


class SignalSelectionRow(Base):
    __tablename__ = "signal_selection"
    __table_args__ = (
        ForeignKeyConstraint(
            ["strategy_run_id", "signal_date"],
            [
                f"{STRATEGY_LAB_SCHEMA}.signal_selection_day.strategy_run_id",
                f"{STRATEGY_LAB_SCHEMA}.signal_selection_day.signal_date",
            ],
            name="fk_signal_selection_day",
        ),
        UniqueConstraint(
            "strategy_run_id",
            "signal_date",
            "rank",
            name="uq_signal_selection_run_date_rank",
        ),
        CheckConstraint("rank >= 1", name="selection_rank_positive"),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": "Selected listing and rank for one decision day of a Signal Dataset.",
        },
    )

    strategy_run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    signal_date: Mapped[date] = mapped_column(Date, primary_key=True)
    listing_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    score: Mapped[object | None] = mapped_column(Numeric(20, 8))
