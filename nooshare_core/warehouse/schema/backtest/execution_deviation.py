"""backtest.execution_deviation — why a target was not (fully) executed.

Physical DDL authority: nooshare-warehouse. Logical owner: nooshare-backtest.

The structured answer to "why did the run not do what the target asked": T+1,
limit-up/limit-down, suspension, missing Raw bar, zero volume, insufficient
cash, no next session, incomplete exit. An unexecuted intention is a row with a
reason — never a silent gap.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base
from nooshare_core.warehouse.schema.backtest.types import LISTING_ID, RATIO, SHARES


class ExecutionDeviation(Base):
    """One target that was not (fully) executed, with its reason."""

    __tablename__ = "execution_deviation"
    __table_args__ = (
        CheckConstraint("seq >= 0", name="non_negative_seq"),
        CheckConstraint("filled_shares <= target_shares", name="no_overfill"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Unexecuted / partially executed targets with structured reasons.",
        },
    )

    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        primary_key=True,
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)

    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    listing_id: Mapped[uuid.UUID] = mapped_column(LISTING_ID, nullable=False)
    target_weight: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=0)
    target_shares: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    filled_shares: Mapped[int] = mapped_column(SHARES, nullable=False, default=0)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
