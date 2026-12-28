"""ju.valuation_daily — 聚源日频估值数据。

生产 parity 表：由 Warehouse 迁移 0020_research_sources_and_shape_parity
按 nooshare_dev 生产形状建立（owner directive 2026-12-26）。数据由聚源
管线（acquisition/ingestion ju 域）生产；本 ORM 提供读取与 lineage 声明。
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

JU_SCHEMA = "ju"


class JuValuationDaily(Base):
    """ju.valuation_daily — 日频估值（PE/PB/PS/PCF/换手/市值）。

    PK: (stock_code, trade_date)
    """

    __tablename__ = "valuation_daily"
    __table_args__ = {
        "schema": JU_SCHEMA,
        "info": {"external": True},  # 聚源管线生产，与 ju 家族约定一致
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="交易日")
    pe_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="市盈率 TTM")
    pb_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="市净率")
    ps_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="市销率")
    pcf_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="市现率")
    turnover_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="换手率")
    capitalization: Mapped[Decimal | None] = mapped_column(Numeric, comment="总股本")
    circulating_market_cap: Mapped[Decimal | None] = mapped_column(Numeric, comment="流通市值")
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric, comment="总市值")
    pe_ratio_lyr: Mapped[Decimal | None] = mapped_column(Numeric, comment="静态市盈率")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )
