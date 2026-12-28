"""backtest.validation_result — per-check outcome of independent validation.

Physical DDL authority: nooshare-warehouse. Logical owner: nooshare-backtest.

Stores the outcome of each independent accounting check per run, so a reader can
see which invariants were actually verified instead of inferring correctness
from a plausible final number. A failed check is stored as FAIL, not omitted.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base


class ValidationResult(Base):
    """One independent validation check outcome for a BacktestRun."""

    __tablename__ = "validation_result"
    __table_args__ = (
        CheckConstraint("status in ('PASS', 'FAIL')", name="status_domain"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Per-check accounting/consistency validation outcomes.",
        },
    )

    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id"),
        primary_key=True,
    )
    check_id: Mapped[str] = mapped_column(Text, primary_key=True)

    status: Mapped[str] = mapped_column(Text, nullable=False)
    expected: Mapped[str | None] = mapped_column(Text)
    actual: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(Text)
    validated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
