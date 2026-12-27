"""finance.cash_flow — 现金流量表（财报快照，三表之一）。

PK (code, report_date)。ingestion snapshot_replace 写入。
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_data.schema.base import Base

FINANCE_SCHEMA = "finance"


class FinanceCashFlow(Base):
    __tablename__ = "cash_flow"
    __table_args__ = {
        "schema": FINANCE_SCHEMA,
        "comment": "现金流量表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    }

    code: Mapped[str] = mapped_column(String(12), primary_key=True, comment="证券代码")
    report_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="报告期")
    pub_date: Mapped[date | None] = mapped_column(Date, comment="披露日")
    operating_cash_flow: Mapped[Decimal | None] = mapped_column(Numeric, comment="经营活动现金流")
    investing_cash_flow: Mapped[Decimal | None] = mapped_column(Numeric, comment="投资活动现金流")
    financing_cash_flow: Mapped[Decimal | None] = mapped_column(Numeric, comment="筹资活动现金流")
    net_cash_flow: Mapped[Decimal | None] = mapped_column(Numeric, comment="现金净增加额")
    cash_equivalents_end: Mapped[Decimal | None] = mapped_column(Numeric, comment="期末现金等价物")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
