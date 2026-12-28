"""cninfo.pub_date — 巨潮年报/半年报披露日期（源 namespace）。

PK (stock_code, period)，period 格式 'YYYYq2'/'YYYYq4'，与 ju.pub_date 同格式，
供 cross_check FULL OUTER JOIN 做跨源披露日期校验。
本表历史数据由 uni/cninfo 采集；uni 退役后冷路径归 nooshare-acquisition、
热路径归 nooshare-ingestion（Go，upsert 不删行）。本仓仅持有 ORM 类型契约。
"""
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Index, Text
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import Base

CNINFO_SCHEMA = "cninfo"


class CninfoPubDate(Base):
    __tablename__ = "pub_date"
    __table_args__ = (
        Index("idx_cninfo_pub_date_date", "pub_date"),
        {
            "schema": CNINFO_SCHEMA,
            "comment": "巨潮年报/半年报披露日；PK (stock_code, period)，跨源校验用。",
        },
    )

    stock_code: Mapped[str] = mapped_column(Text, primary_key=True, comment="证券代码")
    period: Mapped[str] = mapped_column(Text, primary_key=True, comment="报告期(YYYYq2/YYYYq4)")
    pub_date: Mapped[date] = mapped_column(Date, comment="披露日")
    announcement_id: Mapped[str | None] = mapped_column(Text, comment="公告ID(证据锚点)")
    announcement_title: Mapped[str | None] = mapped_column(Text, comment="原始标题")
    raw_ref: Mapped[str | None] = mapped_column(Text, comment="PDF直链(adjunctUrl)")
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default="now()", comment="观测时间"
    )
    refreshed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default="now()", comment="刷新时间"
    )
