"""finance.balance_sheet — 资产负债表（财报快照，三表之一）。

PK (code, report_date)。三表由 ingestion 以 snapshot_replace 语义写入：
每报告期全量快照，缺席行删除。列结构与物理表逐字对齐（dev 实测）。
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_data.schema.base import Base

FINANCE_SCHEMA = "finance"


class FinanceBalanceSheet(Base):
    __tablename__ = "balance_sheet"
    __table_args__ = {
        "schema": FINANCE_SCHEMA,
        "comment": "资产负债表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    }

    code: Mapped[str] = mapped_column(String(12), primary_key=True, comment="证券代码")
    report_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="报告期")
    pub_date: Mapped[date | None] = mapped_column(Date, comment="披露日")
    total_assets: Mapped[Decimal | None] = mapped_column(Numeric, comment="总资产")
    current_assets: Mapped[Decimal | None] = mapped_column(Numeric, comment="流动资产")
    fixed_assets: Mapped[Decimal | None] = mapped_column(Numeric, comment="固定资产")
    cash_and_equivalents: Mapped[Decimal | None] = mapped_column(Numeric, comment="货币资金")
    total_liabilities: Mapped[Decimal | None] = mapped_column(Numeric, comment="总负债")
    current_liabilities: Mapped[Decimal | None] = mapped_column(Numeric, comment="流动负债")
    long_term_liabilities: Mapped[Decimal | None] = mapped_column(Numeric, comment="长期负债")
    shareholders_equity: Mapped[Decimal | None] = mapped_column(Numeric, comment="股东权益")
    minority_interest: Mapped[Decimal | None] = mapped_column(Numeric, comment="少数股东权益")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default="CURRENT_TIMESTAMP")
