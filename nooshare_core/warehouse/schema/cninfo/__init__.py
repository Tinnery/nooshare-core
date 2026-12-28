"""cninfo.* ORM models — 巨潮资讯网披露日期。

来源：nooshare-acquisition（巨潮 HTTP 冷路径 Artifact）→ nooshare-ingestion（Go 热路径入库）。
本仓为 Matrix ORM 实现权威：只持有类型契约与表结构声明，不生产数据、不发业务 DDL。
"""
from nooshare_core.warehouse.schema.cninfo.pub_date import CninfoPubDate

__all__ = ["CninfoPubDate"]
