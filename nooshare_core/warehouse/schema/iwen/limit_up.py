"""iwen.limit_up — 问财涨停数据。

外部只读表：DDL 由 nooshare-uni 采集管线管理，本 ORM 仅用于读取和 lineage 声明。
数据来源：iwencai（问财）JSONL 解析 → sync_iwen.py → iwen.limit_up
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Integer, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

IWEN_SCHEMA = "iwen"


class IwenLimitUp(Base):
    """iwen.limit_up — 涨停板日度数据。

    外部只读表：DDL 由 nooshare-uni 管理，本 ORM 仅用于读取和 lineage 声明。
    PK: (stock_code, trade_date)
    数据范围：2023-01-03 起，约 42K 行。
    """

    __tablename__ = "limit_up"
    __table_args__ = {
        "schema": IWEN_SCHEMA,
        "info": {"external": True},  # 外部表，Alembic 忽略
    }

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True, comment="交易日期")
    stock_name: Mapped[str | None] = mapped_column(Text, comment="股票简称")
    latest_price: Mapped[Decimal | None] = mapped_column(Numeric, comment="最新价")
    change_pct: Mapped[Decimal | None] = mapped_column(Numeric, comment="涨跌幅(%)")
    limit_up_status: Mapped[str | None] = mapped_column(Text, comment="涨停状态")
    limit_up_type: Mapped[str | None] = mapped_column(Text, comment="涨停类型（放量/一字等）")
    limit_up_seal_amount: Mapped[Decimal | None] = mapped_column(Numeric, comment="封单额（元）")
    limit_up_seal_volume: Mapped[Decimal | None] = mapped_column(Numeric, comment="封单量（股）")
    first_limit_up_time: Mapped[str | None] = mapped_column(Text, comment="首次涨停时间")
    final_limit_up_time: Mapped[str | None] = mapped_column(Text, comment="最终涨停时间")
    continuous_days: Mapped[int | None] = mapped_column(Integer, comment="连续涨停天数")
    limit_up_open_count: Mapped[int | None] = mapped_column(Integer, comment="涨停开板次数")
    limit_up_reason: Mapped[str | None] = mapped_column(Text, comment="涨停原因类别")
    days_boards: Mapped[str | None] = mapped_column(Text, comment="几天几板")
    market_type: Mapped[str | None] = mapped_column(Text, comment="市场类型（主板/创业板/ST等）")
    circulating_market_cap: Mapped[Decimal | None] = mapped_column(Numeric, comment="流通市值")
    seal_vol_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="封单量占成交量比")
    seal_cap_ratio: Mapped[Decimal | None] = mapped_column(Numeric, comment="封单量占流通A股比")
    limit_up_detail: Mapped[str | None] = mapped_column(Text, comment="涨停明细数据（JSON）")
    refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default="now()",
        comment="最后刷新时间",
    )
