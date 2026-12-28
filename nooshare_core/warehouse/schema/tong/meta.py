"""Tong metadata tables (gbbq, symbol_meta).

gbbq: 除权除息事件表（原始数据，不可变）
  - PK: (symbol, date, category, source)
  - category=1: 除权除息（c1 现金分红/10股, c2 配股价/股, c3 送转/10股, c4 配股数/10股）
  - category=2: 股本变更（c1 总股本, c2 流通股本）
  - 除权参考价公式: P_ex = (P_pre - c1/10 + c2*c4/10) / (1 + c3/10 + c4/10)

symbol_meta: 证券元信息（分类标识）
  - PK: (symbol, source)
  - class: stock/bstock/index/etf/block
"""

from datetime import datetime

from sqlalchemy import Date, DateTime, Integer, LargeBinary, Numeric, SmallInteger, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import TONG_SCHEMA, Base


class Gbbq(Base):
    """除权除息事件表（原始数据，不可变）。

    PK: (symbol, date, category, source)
    category=1: 除权除息事件
    category=2: 股本变更
    """

    __tablename__ = "gbbq"
    __table_args__ = {"schema": TONG_SCHEMA}

    symbol: Mapped[str] = mapped_column(Text, primary_key=True)
    stock_code: Mapped[str] = mapped_column(Text)
    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[int] = mapped_column(Integer, primary_key=True)
    c1: Mapped[float | None] = mapped_column(Numeric(12, 4))
    c2: Mapped[float | None] = mapped_column(Numeric(12, 4))
    c3: Mapped[float | None] = mapped_column(Numeric(12, 4))
    c4: Mapped[float | None] = mapped_column(Numeric(12, 4))
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx", server_default="tdx"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    raw_market: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    raw_record: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, default=b"", server_default="\\x"
    )
    # 生产 parity 列（nooshare_dev 现行形状，0020/0022 迁移补齐）：
    pub_date: Mapped[date | None] = mapped_column(Date, comment="公告日期")
    record_ordinal: Mapped[int] = mapped_column(
        Integer, primary_key=True, comment="源文件内记录序号（同日多记录的 PK 成分，producer 已生产）"
    )


class SymbolMeta(Base):
    """证券元信息（分类标识）。

    PK: (symbol, source)
    class: stock/bstock/index/etf/block
    """

    __tablename__ = "symbol_meta"
    __table_args__ = {"schema": TONG_SCHEMA}

    symbol: Mapped[str] = mapped_column(Text, primary_key=True)
    class_: Mapped[str] = mapped_column("class", Text)
    source: Mapped[str] = mapped_column(
        Text, primary_key=True, default="tdx", server_default="tdx"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class GbbqQuarantine(Base):
    """GBBQ 隔离记录（无法归属交易所/代码长度非法/日期非法的记录）。

    PK: (stock_code, date, category, reason)
    原始证据不可覆盖，供人工复核。
    """

    __tablename__ = "gbbq_quarantine"
    __table_args__ = {"schema": TONG_SCHEMA}

    reason: Mapped[str] = mapped_column(Text, primary_key=True)
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    raw_market: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    category: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[int] = mapped_column(Integer, primary_key=True)
    c1_bits: Mapped[int] = mapped_column(Integer)
    c2_bits: Mapped[int] = mapped_column(Integer)
    c3_bits: Mapped[int] = mapped_column(Integer)
    c4_bits: Mapped[int] = mapped_column(Integer)
    raw_record: Mapped[bytes] = mapped_column(LargeBinary)
    source: Mapped[str] = mapped_column(
        Text, default="tdx", server_default="tdx"
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # 生产 parity 列（nooshare_dev 现行形状，0020/0022 迁移补齐）：
    record_ordinal: Mapped[int] = mapped_column(
        Integer, primary_key=True, comment="源文件内记录序号（PK 成分）"
    )
