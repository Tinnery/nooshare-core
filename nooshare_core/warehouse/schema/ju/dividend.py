"""ju.dividend — 分红送股。"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base


class JuDividend(Base):
    __tablename__ = "dividend"
    __table_args__ = {"schema": "ju", "info": {"external": True}}
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    report_date: Mapped[date] = mapped_column(Date, primary_key=True)
    bonus_amount_rmb: Mapped[Decimal | None] = mapped_column(Numeric)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        server_default="now()")
