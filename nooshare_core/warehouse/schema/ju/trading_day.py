"""ju.trading_day — 聚源交易日历。

外部只读表：DDL 由聚源数据管线管理，本 ORM 仅用于读取和 lineage 声明。
"""

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

JU_SCHEMA = "ju"


class JuTradingDay(Base):
    """ju.trading_day — 交易日历。

    外部只读表：DDL 由外部管理，本 ORM 仅用于读取和 lineage 声明。
    PK: (trade_date,)
    """

    __tablename__ = "trading_day"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="交易日期")
    is_trading_day: Mapped[bool | None] = mapped_column(Boolean, comment="是否交易日")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="最后刷新时间（生产 parity：0020 起为 timestamptz）"
    )
