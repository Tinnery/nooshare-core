"""finance.* ORM models — 财报三表 + 季报。

来源：nooshare-acquisition（akshare 冷路径 Artifact）→ nooshare-ingestion（Go 热路径入库）。
本仓为 Matrix ORM 实现权威：只持有类型契约与表结构声明，不生产数据、不发业务 DDL。
表在共享库已由 ingestion 热路径建立；本仓迁移为幂等 adopt（见 migrations）。
"""
from nooshare_core.warehouse.schema.finance.balance_sheet import FinanceBalanceSheet
from nooshare_core.warehouse.schema.finance.income_statement import FinanceIncomeStatement
from nooshare_core.warehouse.schema.finance.cash_flow import FinanceCashFlow
from nooshare_core.warehouse.schema.finance.quarterly_report import FinanceQuarterlyReport

__all__ = [
    "FinanceBalanceSheet", "FinanceIncomeStatement",
    "FinanceCashFlow", "FinanceQuarterlyReport",
]
