"""Tong tick data tables (g4tic_tick_record, g4tic_tick, g4tic_tick_ingest_manifest).

g4tic_tick_record: tick 记录元数据表
  - PK: (date, market, code, source)
  - 记录每个 HTC 文件的元信息（header0/1/2, declared, decoded, status 等）
  - status: 'decoded' | 'empty'

g4tic_tick: 逐笔成交表
  - PK: (date, market, code, seq, source)
  - 每笔成交一行
  - price_raw4: 源价格 ×10000（无损整数）
  - price: price_raw4 / 10000（便于查询）
  - volume: 手（不是股）
  - count: 源成交笔数

g4tic_tick_ingest_manifest: 逐笔落库来源批次清单（P1-D 来源治理）
  - PK: (trade_date, source)
  - 治理表：钉住每批次输入身份（zip/htc SHA256 + decoder_version），
    同身份已 completed 幂等 skip，身份变化须显式 rebuild 原子替换。
  - 不是业务数据表的附加审计列；与「业务表无版本/写入时间状态机」
    的全局判据不冲突（nooshare-tong docs/migrations/009 为 producer 侧权威 DDL）。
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
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import TONG_SCHEMA, Base


class G4ticTickRecord(Base):
    """tick 记录元数据表。

    PK: (date, market, code, source)
    记录每个 HTC 文件的元信息。
    """

    __tablename__ = "g4tic_tick_record"
    __table_args__ = (
        CheckConstraint("status IN ('decoded', 'empty')", name="status_check"),
        CheckConstraint("market BETWEEN 0 AND 2", name="market_check"),
        CheckConstraint("decoded >= 0 AND decoded <= declared", name="counts_check"),
        {"schema": TONG_SCHEMA},
    )

    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    symbol: Mapped[str] = mapped_column(Text)
    class_: Mapped[str] = mapped_column("class", Text)
    extra3: Mapped[int | None] = mapped_column(SmallInteger)
    header0: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    header1: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    header2: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    declared: Mapped[int] = mapped_column(Integer)
    decoded: Mapped[int] = mapped_column(Integer)
    decoded_bytes: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    out_of_session: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    halt_side_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx_g4tic", server_default="tdx_g4tic"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class G4ticTick(Base):
    """逐笔成交表。

    PK: (date, market, code, seq, source)
    每笔成交一行。
    volume 单位：手（不是股）。
    """

    __tablename__ = "g4tic_tick"
    __table_args__ = (
        CheckConstraint("market BETWEEN 0 AND 2", name="market_check"),
        CheckConstraint("side BETWEEN 0 AND 2", name="side_check"),
        CheckConstraint("seq >= 0", name="seq_check"),
        {"schema": TONG_SCHEMA},
    )

    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    market: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    symbol: Mapped[str] = mapped_column(Text)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    time_sec: Mapped[int] = mapped_column(Integer)
    side: Mapped[int] = mapped_column(SmallInteger)
    price_raw4: Mapped[int] = mapped_column(BigInteger)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    volume: Mapped[int] = mapped_column(BigInteger)
    count: Mapped[int] = mapped_column(Integer)
    reserved: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx_g4tic", server_default="tdx_g4tic"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class G4ticTickIngestManifest(Base):
    """逐笔落库来源批次清单（P1-D）。

    PK: (trade_date, source)。producer 是 nooshare-tong 的 htc-to-pg：
    全量入库先登记 running，写完校验 persisted==decoded 后置 completed。
    只有 completed 的行代表被接受的数据集。
    """

    __tablename__ = "g4tic_tick_ingest_manifest"
    __table_args__ = (
        CheckConstraint(
            "import_status IN ('pending', 'running', 'completed', 'failed')",
            name="status_check",
        ),
        CheckConstraint(
            "decoded_tick_count IS NULL OR decoded_tick_count >= 0",
            name="counts_check",
        ),
        Index(
            "idx_g4tic_tick_ingest_manifest_status",
            "import_status",
        ),
        Index(
            "idx_g4tic_tick_ingest_manifest_htc_sha",
            "extracted_htc_sha256",
        ),
        {"schema": TONG_SCHEMA},
    )

    trade_date: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx_g4tic", server_default="tdx_g4tic"
    )
    source_object_identity: Mapped[str] = mapped_column(Text)
    source_zip_sha256: Mapped[str | None] = mapped_column(Text)
    extracted_htc_sha256: Mapped[str] = mapped_column(Text)
    decoder_version: Mapped[str] = mapped_column(Text)
    input_record_count: Mapped[int | None] = mapped_column(BigInteger)
    decoded_tick_count: Mapped[int | None] = mapped_column(BigInteger)
    persisted_tick_count: Mapped[int | None] = mapped_column(BigInteger)
    import_status: Mapped[str] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
