"""ju.paused_period — 聚源停牌区间。

外部只读表：DDL 由聚源数据管线管理，本 ORM 仅用于读取和 lineage 声明。
"""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

JU_SCHEMA = "ju"


class JuPausedPeriod(Base):
    """ju.paused_period — 停牌区间。

    外部只读表：DDL 由外部管理，本 ORM 仅用于读取和 lineage 声明。
    PK: (stock_code, start_date)
    """

    __tablename__ = "paused_period"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    start_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="停牌起始日")
    end_date: Mapped[date | None] = mapped_column(Date, comment="停牌结束日；NULL 表示仍在停牌")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )
