"""finance.quarterly_report — 季度业绩快报（只增不删）。

PK (code, report_date)。ingestion 以 upsert_rows 语义按报告期写入：只 UPSERT，
不删除缺席行（写 Q3 不删 Q2）。与财报三表的 snapshot_replace 语义不同。
精度对齐物理表：eps/roe/yoy 为 NUMERIC(10,4)，revenue/net_profit 无精度约束。
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_data.schema.base import Base

FINANCE_SCHEMA = "finance"


class FinanceQuarterlyReport(Base):
    __tablename__ = "quarterly_report"
    __table_args__ = {
        "schema": FINANCE_SCHEMA,
        "comment": "季度业绩快报；PK (code, report_date)，ingestion upsert_rows 只增不删。",
    }

    code: Mapped[str] = mapped_column(String(12), primary_key=True, comment="证券代码")
    report_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="报告期")
    eps: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), comment="每股收益")
    roe: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), comment="净资产收益率(%)")
    revenue: Mapped[Decimal | None] = mapped_column(Numeric, comment="营业收入(年初至今累计)")
    revenue_yoy: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), comment="营收同比(%)")
    net_profit: Mapped[Decimal | None] = mapped_column(Numeric, comment="净利润(年初至今累计)")
    net_profit_yoy: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), comment="净利同比(%)")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
