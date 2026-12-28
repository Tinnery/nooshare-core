"""capital.margin_trading — 两融余额观测（实体-观测模型）。

PK (stock_code, trade_date, source_id)：源身份是列，多源各自独立留存，不互相覆盖。
ingestion 以纯 upsert 语义写入（不删行），并做双源对账闸门。
列结构与物理表逐字对齐（dev 实测 + Go schema.go）。
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, Date, DateTime, Index, Numeric, SmallInteger, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

CAPITAL_SCHEMA = "capital"


class CapitalMarginTrading(Base):
    __tablename__ = "margin_trading"
    __table_args__ = (
        Index("idx_margin_trade_date", "trade_date"),
        Index("idx_margin_source", "source_id"),
        {
            "schema": CAPITAL_SCHEMA,
            "comment": "两融余额观测；PK (stock_code, trade_date, source_id)，ingestion 纯 upsert 不删行。",
        },
    )

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="交易日期")
    source_id: Mapped[str] = mapped_column(Text, primary_key=True, comment="来源标识(sse/szse)")
    fin_balance: Mapped[Decimal | None] = mapped_column(Numeric, comment="融资余额")
    fin_buy_amount: Mapped[Decimal | None] = mapped_column(Numeric, comment="融资买入额")
    fin_repay_amount: Mapped[Decimal | None] = mapped_column(Numeric, comment="融资偿还额")
    sec_balance: Mapped[Decimal | None] = mapped_column(Numeric, comment="融券余额")
    sec_lend_qty: Mapped[Decimal | None] = mapped_column(Numeric, comment="融券余量")
    sec_lend_amount: Mapped[Decimal | None] = mapped_column(Numeric, comment="融券卖出量")
    sec_repay_amount: Mapped[Decimal | None] = mapped_column(Numeric, comment="融券偿还量")
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default="now()", comment="观测时间"
    )
    raw_ref: Mapped[int | None] = mapped_column(BigInteger, comment="原始引用")
    quality: Mapped[int | None] = mapped_column(SmallInteger, server_default="100", comment="质量标记")
    effective_from: Mapped[date] = mapped_column(Date, comment="有效起日")
    effective_to: Mapped[date | None] = mapped_column(Date, comment="有效止日")
    is_current: Mapped[bool | None] = mapped_column(Boolean, server_default="true", comment="是否当前")
    row_hash: Mapped[str | None] = mapped_column(Text, comment="业务值行摘要")
