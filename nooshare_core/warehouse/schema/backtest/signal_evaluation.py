"""backtest.signal_evaluation_* — Signal Evaluation facts (research-only mode).

Physical DDL authority: nooshare-warehouse. Logical owner: nooshare-backtest.

Signal Evaluation is a distinct Host mode from Portfolio Backtest: it consumes an
immutable Signal Dataset and reports per-signal forward returns. It owns no cash,
positions, orders, fills or equity, and its run identity is separate from
``backtest_run`` — an evaluation can never masquerade as a portfolio result.

Integrity rules encoded here:
  * ``forward_return`` may only be present for status OK; a not-matured or
    bar-less observation stores NULL rather than a fabricated 0;
  * every row carries the horizon it belongs to, so each horizon's statistics are
    computed over its own sample set;
  * exclusions are stored per reason alongside the statistics.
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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base
from nooshare_core.warehouse.schema.backtest.types import LISTING_ID, PRICE, RATIO

EVALUATION_STATUSES = ("OK", "NOT_MATURED", "NO_BAR", "NO_REFERENCE")


class SignalEvaluationRun(Base):
    """One Signal Evaluation run identity and its explicit semantics."""

    __tablename__ = "signal_evaluation_run"
    __table_args__ = (
        Index("ix_signal_evaluation_run_strategy", "strategy_run_id"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Signal Evaluation run identity; distinct from backtest_run.",
        },
    )

    evaluation_run_id: Mapped[str] = mapped_column(Text, primary_key=True)

    # Consumed StrategyRun identity, by value (no cross-schema FK).
    strategy_run_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_run_schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_run_content_hash: Mapped[str] = mapped_column(Text, nullable=False)

    price_convention: Mapped[str] = mapped_column(Text, nullable=False)
    reference_basis: Mapped[str] = mapped_column(Text, nullable=False)
    horizons: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    universe_tag: Mapped[str | None] = mapped_column(Text)
    universe_size: Mapped[int | None] = mapped_column(Integer)
    # Signal Cohort Window: inclusive signal_date filter for this study sample.
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    # Observation Window: loaded official trading days used for forward returns.
    # Nullable only so pre-0018 rows are not rewritten; new runs always set both.
    observation_start_date: Mapped[date | None] = mapped_column(Date)
    observation_end_date: Mapped[date | None] = mapped_column(Date)

    signal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    replayability: Mapped[str] = mapped_column(Text, nullable=False, default="LIMITED")
    input_fingerprint: Mapped[dict | None] = mapped_column(JSONB)
    # Aggregated event-level research statistics sourced from immutable StrategyRun result_summary.
    # This is deliberately separate from Signal Dataset forward-return rows and Portfolio Backtest facts.
    event_evaluation: Mapped[dict | None] = mapped_column(JSONB)
    # Deterministic digest of the published evaluation. Lets a repeated
    # publication be recognized as identical instead of being rejected as a
    # conflict or silently overwriting a finished evaluation.
    result_content_hash: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SignalForwardReturnRow(Base):
    """One (signal, horizon) observation, including the honest non-observations."""

    __tablename__ = "signal_forward_return"
    __table_args__ = (
        CheckConstraint(
            "status in ('OK', 'NOT_MATURED', 'NO_BAR', 'NO_REFERENCE')",
            name="status_domain",
        ),
        CheckConstraint(
            "(status = 'OK') = (forward_return IS NOT NULL)",
            name="return_only_when_ok",
        ),
        CheckConstraint("horizon_days > 0", name="positive_horizon"),
        Index("ix_signal_forward_return_run", "evaluation_run_id"),
        Index("ix_signal_forward_return_listing", "evaluation_run_id", "listing_id"),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Per-signal forward returns; NULL return means not observed.",
        },
    )

    evaluation_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(
            f"{BACKTEST_SCHEMA}.signal_evaluation_run.evaluation_run_id",
            ondelete="CASCADE",
        ),
        primary_key=True,
    )
    signal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    horizon_days: Mapped[int] = mapped_column(Integer, primary_key=True)

    listing_id: Mapped[uuid.UUID] = mapped_column(LISTING_ID, nullable=False)
    signal_date: Mapped[date] = mapped_column(Date, nullable=False)
    signal_type: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)

    reference_date: Mapped[date | None] = mapped_column(Date)
    reference_price: Mapped[Decimal | None] = mapped_column(PRICE)
    observation_date: Mapped[date | None] = mapped_column(Date)
    observation_price: Mapped[Decimal | None] = mapped_column(PRICE)
    forward_return: Mapped[Decimal | None] = mapped_column(RATIO)


class SignalEvaluationSummaryRow(Base):
    """Per-horizon statistics over that horizon's own valid sample set."""

    __tablename__ = "signal_evaluation_summary"
    __table_args__ = (
        CheckConstraint("sample_count >= 0", name="non_negative_samples"),
        CheckConstraint("excluded_count >= 0", name="non_negative_exclusions"),
        CheckConstraint(
            "(sample_count > 0) = (mean_return IS NOT NULL)",
            name="statistics_only_with_samples",
        ),
        {
            "schema": BACKTEST_SCHEMA,
            "comment": "Per-horizon forward-return statistics and exclusions.",
        },
    )

    evaluation_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(
            f"{BACKTEST_SCHEMA}.signal_evaluation_run.evaluation_run_id",
            ondelete="CASCADE",
        ),
        primary_key=True,
    )
    horizon_days: Mapped[int] = mapped_column(Integer, primary_key=True)

    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    excluded_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mean_return: Mapped[Decimal | None] = mapped_column(RATIO)
    median_return: Mapped[Decimal | None] = mapped_column(RATIO)
    win_rate: Mapped[Decimal | None] = mapped_column(RATIO)
    min_return: Mapped[Decimal | None] = mapped_column(RATIO)
    max_return: Mapped[Decimal | None] = mapped_column(RATIO)
    exclusions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
