"""ju.valuation — 聚源估值数据。

外部只读表：DDL 由聚源数据管线管理，本 ORM 仅用于读取和 lineage 声明。
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

JU_SCHEMA = "ju"


class JuValuation(Base):
    """ju.valuation — 估值数据。

    外部只读表：DDL 由外部管理，本 ORM 仅用于读取和 lineage 声明。
    PK: (stock_code, start_date)
    """

    __tablename__ = "valuation"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    start_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="生效起始日")
    end_date: Mapped[date | None] = mapped_column(Date, comment="生效结束日")
    capitalization: Mapped[Decimal | None] = mapped_column(Numeric, comment="总股本")
    circulating_cap: Mapped[Decimal | None] = mapped_column(Numeric, comment="流通股本")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )
