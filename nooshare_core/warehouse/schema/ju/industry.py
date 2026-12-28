"""ju.industry — 行业分类。"""
from datetime import datetime

from sqlalchemy import DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base


class JuIndustry(Base):
    __tablename__ = "industry"
    __table_args__ = {"schema": "ju", "info": {"external": True}}
    stock_code: Mapped[str] = mapped_column(Text, primary_key=True)
    industry_code: Mapped[str | None] = mapped_column(Text)
    industry_name: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
        server_default="now()")
