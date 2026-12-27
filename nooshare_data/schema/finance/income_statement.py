"""finance.income_statement — 利润表（财报快照，三表之一）。

PK (code, report_date)。eps 保留物理表精度 NUMERIC(10,4)，其余金额无精度约束。
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_data.schema.base import Base

FINANCE_SCHEMA = "finance"


class FinanceIncomeStatement(Base):
    __tablename__ = "income_statement"
    __table_args__ = {
        "schema": FINANCE_SCHEMA,
        "comment": "利润表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    }

    code: Mapped[str] = mapped_column(String(12), primary_key=True, comment="证券代码")
    report_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="报告期")
    pub_date: Mapped[date | None] = mapped_column(Date, comment="披露日")
    revenue: Mapped[Decimal | None] = mapped_column(Numeric, comment="营业总收入")
    operating_revenue: Mapped[Decimal | None] = mapped_column(Numeric, comment="营业收入")
    interest_income: Mapped[Decimal | None] = mapped_column(Numeric, comment="利息收入")
    fee_income: Mapped[Decimal | None] = mapped_column(Numeric, comment="手续费收入")
    operating_cost: Mapped[Decimal | None] = mapped_column(Numeric, comment="营业成本")
    operating_expense: Mapped[Decimal | None] = mapped_column(Numeric, comment="营业费用")
    interest_expense: Mapped[Decimal | None] = mapped_column(Numeric, comment="利息支出")
    gross_profit: Mapped[Decimal | None] = mapped_column(Numeric, comment="毛利润")
    operating_profit: Mapped[Decimal | None] = mapped_column(Numeric, comment="营业利润")
    net_profit: Mapped[Decimal | None] = mapped_column(Numeric, comment="净利润")
    net_profit_parent: Mapped[Decimal | None] = mapped_column(Numeric, comment="归母净利润")
    eps: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), comment="每股收益")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
