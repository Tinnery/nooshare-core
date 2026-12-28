"""ju.limit_ratio — 聚源涨跌停比例。

外部只读表：DDL 由聚源数据管线管理，本 ORM 仅用于读取和 lineage 声明。
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

JU_SCHEMA = "ju"


class JuLimitRatio(Base):
    """ju.limit_ratio — 涨跌停比例区间。

    外部只读表：DDL 由外部管理，本 ORM 仅用于读取和 lineage 声明。
    PK: (stock_code, start_date)
    """

    __tablename__ = "limit_ratio"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    start_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="生效起始日")
    end_date: Mapped[date | None] = mapped_column(Date, comment="生效结束日；NULL 表示仍有效")
    limit_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="涨跌停比例")
    is_current: Mapped[bool | None] = mapped_column(Boolean,
        server_default="false", comment="是否当前有效")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )
