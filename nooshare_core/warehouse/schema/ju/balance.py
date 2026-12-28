"""ju.balance — 资产负债表。"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base


class JuBalance(Base):
    __tablename__ = "balance"
    __table_args__ = {"schema": "ju", "info": {"external": True}}
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    stat_date: Mapped[date] = mapped_column(Date, primary_key=True)
    pub_date: Mapped[date | None] = mapped_column(Date)
    total_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    total_liability: Mapped[Decimal | None] = mapped_column(Numeric)
    total_owner_equities: Mapped[Decimal | None] = mapped_column(Numeric)
    cash_equivalents: Mapped[Decimal | None] = mapped_column(Numeric)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        server_default="now()")
