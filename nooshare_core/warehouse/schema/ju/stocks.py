"""ju.stocks and ju.name_history — external read-only ORM.

These tables are managed by 聚源 (JuHui) data provider.
DDL is NOT managed by topology Alembic.
"""

from datetime import datetime

from sqlalchemy import Date, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

JU_SCHEMA = "ju"


class JuStocks(Base):
    """ju.stocks — 聚源股票基础信息表。

    外部只读表：DDL 由外部管理，本 ORM 仅用于读取和 lineage 声明。
    """

    __tablename__ = "stocks"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    display_name: Mapped[str] = mapped_column(Text, nullable=False, comment="显示名称")
    exchange: Mapped[str | None] = mapped_column(Text, comment="交易所")
    start_date: Mapped[datetime | None] = mapped_column(Date, comment="上市日期")
    end_date: Mapped[datetime | None] = mapped_column(Date, comment="退市日期")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )


class JuNameHistory(Base):
    """ju.name_history — 聚源股票更名历史表。

    外部只读表：DDL 由外部管理，本 ORM 仅用于读取和 lineage 声明。
    """

    __tablename__ = "name_history"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    org_name: Mapped[str | None] = mapped_column(Text, comment="原名称")
    new_name: Mapped[str] = mapped_column(Text, primary_key=True, comment="新名称")
    start_date: Mapped[datetime] = mapped_column(Date, primary_key=True, comment="生效日期")
    pub_date: Mapped[datetime | None] = mapped_column(Date, comment="公告日期")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )
