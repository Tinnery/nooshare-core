"""ju.pub_date — 公告日期。"""
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base


class JuPubDate(Base):
    __tablename__ = "pub_date"
    __table_args__ = {"schema": "ju", "info": {"external": True}}
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    period: Mapped[str] = mapped_column(Text, primary_key=True)
    pub_date: Mapped[date | None] = mapped_column(Date)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        server_default="now()")
