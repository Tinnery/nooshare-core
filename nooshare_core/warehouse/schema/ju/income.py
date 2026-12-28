"""ju.income — 利润表。"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base


class JuIncome(Base):
    __tablename__ = "income"
    __table_args__ = {"schema": "ju", "info": {"external": True}}
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    stat_date: Mapped[date] = mapped_column(Date, primary_key=True)
    pub_date: Mapped[date | None] = mapped_column(Date)
    operating_revenue: Mapped[Decimal | None] = mapped_column(Numeric)
    operating_cost: Mapped[Decimal | None] = mapped_column(Numeric)
    operating_profit: Mapped[Decimal | None] = mapped_column(Numeric)
    net_profit: Mapped[Decimal | None] = mapped_column(Numeric)
    np_parent_company_owners: Mapped[Decimal | None] = mapped_column(Numeric)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        server_default="now()")
