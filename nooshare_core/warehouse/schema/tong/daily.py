"""Tong daily bar tables (stock/index/ETF).

These tables store raw daily OHLCV data from TDX .day binary files.
Each asset class has its own table with identical structure:
- PK: (symbol, date, source)
- Prices: numeric(12,4) — widened from numeric(12,2) in migration 008
- price_divisor: SMALLINT (100 or 1000) — added in migration 013
- Volume/Amount: numeric(20,2)
- date: INTEGER YYYYMMDD format (matches .day file format)
- ingested_at: TIMESTAMPTZ (write time, for audit only)

Design notes:
- Index tables have no adjustment fields (indices don't have ex-rights concept)
- ETF tables have no IOPV field (not present in TDX .day files)
- All three tables share identical column structure for consistency
- source field defaults to 'tdx' for lineage tracking
- price_divisor stores the TDX decode divisor (100 for stocks/indices, 1000 for ETF/B-shares)
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import TONG_SCHEMA, Base


class StockDaily(Base):
    """Stock daily bars (including B-shares).

    PK: (symbol, date, source)
    Prices widened to numeric(12,4) in migration 008 to support厘级 quotes.
    price_divisor added in migration 013 to preserve TDX decode metadata.
    Volume unit: 股 (shares). Amount unit: 元 (CNY).
    """

    __tablename__ = "stock_daily"
    __table_args__ = {"schema": TONG_SCHEMA}

    symbol: Mapped[str] = mapped_column(Text, primary_key=True)
    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    high: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    low: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    close: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    volume: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx", server_default="tdx"
    )
    price_divisor: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=100, server_default="100"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class IndexDaily(Base):
    """Index daily bars.

    PK: (symbol, date, source)
    No adjustment fields — indices don't have ex-rights concept.
    price_divisor added in migration 013 to preserve TDX decode metadata.
    """

    __tablename__ = "index_daily"
    __table_args__ = {"schema": TONG_SCHEMA}

    symbol: Mapped[str] = mapped_column(Text, primary_key=True)
    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    high: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    low: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    close: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    volume: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx", server_default="tdx"
    )
    price_divisor: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=100, server_default="100"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ETFDaily(Base):
    """ETF daily bars.

    PK: (symbol, date, source)
    No IOPV field — not present in TDX .day files.
    Prices widened to numeric(12,4) in migration 008.
    price_divisor added in migration 013 to preserve TDX decode metadata.
    """

    __tablename__ = "etf_daily"
    __table_args__ = {"schema": TONG_SCHEMA}

    symbol: Mapped[str] = mapped_column(Text, primary_key=True)
    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    high: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    low: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    close: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    volume: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx", server_default="tdx"
    )
    price_divisor: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=1000, server_default="1000"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class DailyIngestManifest(Base):
    """日线落库来源批次清单（批次级幂等）。

    PK: (batch_id, source)。batch_id = hsjday.zip SHA256 前16位。
    producer 是 nooshare-tong 的 tong-cli process：
      同 SHA 已 completed -> skip；输入变化需显式 -rebuild 全量替换。
    只有 completed 的行代表被接受的数据集。这是治理层来源记录，不是业务表审计列。
    """

    __tablename__ = "daily_ingest_manifest"
    __table_args__ = (
        # 命名约定（db/base.py: ck_%(table_name)s_%(constraint_name)s）会加
        # ck_<table>_ 前缀，故此处只给后缀，与同域 G4ticTickIngestManifest 一致。
        # 编译结果 ck_daily_ingest_manifest_status_chk 与 producer DDL
        # （docs/migrations/015: daily_ingest_manifest_status_chk）不同名，
        # 这是有意的：本仓 Alembic 账本只覆盖 market schema，不管理 tong DDL。
        CheckConstraint(
            "import_status IN ('pending', 'running', 'completed', 'failed')",
            name="status_chk",
        ),
        Index("idx_daily_ingest_manifest_status", "import_status"),
        Index("idx_daily_ingest_manifest_hsjday_sha", "hsjday_sha256"),
        {
            "schema": TONG_SCHEMA,
            "comment": "日线落库来源批次清单（源 ZIP SHA 幂等；输入变化需显式 rebuild）",
        },
    )

    batch_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx", server_default="tdx"
    )
    hsjday_sha256: Mapped[str] = mapped_column(Text)
    gbbq_sha256: Mapped[str | None] = mapped_column(Text)
    source_object_identity: Mapped[str] = mapped_column(Text)
    day_file_count: Mapped[int | None] = mapped_column(Integer)
    parsed_record_count: Mapped[int | None] = mapped_column(BigInteger)
    gbbq_record_count: Mapped[int | None] = mapped_column(BigInteger)
    gbbq_quarantine_count: Mapped[int | None] = mapped_column(Integer)
    persisted_counts: Mapped[dict | None] = mapped_column(JSONB)
    import_status: Mapped[str] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
