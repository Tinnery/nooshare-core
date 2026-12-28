"""backtest.run_manifest — frozen result + input-evidence bundle for a BacktestRun.

Stores the serialized RunManifest (dual identity, five-field input fingerprints,
result summary, counts) as JSONB plus denormalized counts for queryability. The
manifest is the replay evidence: it freezes what the run consumed and produced.

P0 replay honesty: the fingerprint detects input change but does NOT promise
recovery of market rows Marketdata has since overwritten; ``replayability`` on
backtest_run states the actual guarantee (LIMITED in P0).
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import BACKTEST_SCHEMA, Base


class RunManifestRecord(Base):
    __tablename__ = "run_manifest"
    __table_args__ = (
        {"schema": BACKTEST_SCHEMA, "comment": "Frozen BacktestRun result + input-evidence bundle."},
    )

    backtest_run_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(
            f"{BACKTEST_SCHEMA}.backtest_run.backtest_run_id", ondelete="CASCADE"
        ),
        primary_key=True,
    )

    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    input_fingerprints: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    signal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    order_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fill_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejected_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Canonical-kernel event chain counts (0 for the legacy minimal executor,
    # which produced no trades / equity curve / exit events).
    trade_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    exit_event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deviation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    equity_point_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ledger_entry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Execution semantics disclosure: which engine, allocation policy, cost
    # model, rule set and price convention produced these numbers. A result
    # without its semantics is not comparable to another result.
    execution_engine: Mapped[str | None] = mapped_column(Text)
    execution_semantics: Mapped[dict | None] = mapped_column(JSONB)
    fill_policy: Mapped[str | None] = mapped_column(Text)

    # Deterministic digest of the published result. Used to tell an identical
    # re-publication (idempotent, returns the existing run) from a conflicting
    # one (rejected) — a completed run is never overwritten.
    result_content_hash: Mapped[str | None] = mapped_column(Text)

    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
