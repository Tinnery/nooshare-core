"""ju.index_member — 指数成分股。"""
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base


class JuIndexMember(Base):
    __tablename__ = "index_member"
    __table_args__ = {"schema": "ju", "info": {"external": True}}
    index_code: Mapped[str] = mapped_column(Text, primary_key=True)
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    snapshot_date: Mapped[date] = mapped_column(Date, primary_key=True)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        server_default="now()")
