"""capital.* ORM models — 两融观测。

来源：nooshare-acquisition（akshare 两融 sse/szse 冷路径 Artifact）→ nooshare-ingestion（Go 热路径入库）。
本仓为 Matrix ORM 实现权威：只持有类型契约与表结构声明，不生产数据、不发业务 DDL。
"""
from nooshare_core.warehouse.schema.capital.margin_trading import CapitalMarginTrading

__all__ = ["CapitalMarginTrading"]
