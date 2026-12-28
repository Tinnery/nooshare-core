"""Create/adopt the finance schema tables owned by nooshare-data.

Revision ID: 0001_finance_schema
Revises:
Create Date: 2026-12-28

Scope and authority
-------------------
This repository's migration ledger manages only the ``finance`` schema:
``finance.balance_sheet``, ``finance.income_statement``,
``finance.cash_flow`` and ``finance.quarterly_report``.  Those four tables are
the exact SQLAlchemy metadata in ``nooshare_data.schema.finance``.

Other ORM modules in this repository (market, ju, tong, backtest, strategy_lab)
mirror schemas whose physical DDL and Alembic authority remain in
nooshare-warehouse; this revision intentionally does not create, alter or drop
them.

Existing ``finance`` tables may already exist because nooshare-ingestion
created them through its hot path.  Upgrade therefore creates each table only
when absent (idempotent adopt) and never overwrites existing objects or data.
Downgrade drops only the four tables defined by this revision and leaves the
``finance`` schema (and any unrelated objects) untouched so it cannot
accidentally remove other business objects.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001_finance_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "finance"
TABLES = (
    "balance_sheet",
    "income_statement",
    "cash_flow",
    "quarterly_report",
)


def _table_exists(table_name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table_name, schema=SCHEMA)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), nullable=True, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=True, server_default=sa.text("now()")),
    ]


def _create_if_missing(table_name: str, columns: list[sa.Column], comment: str) -> None:
    if _table_exists(table_name):
        return
    op.create_table(
        table_name,
        *columns,
        sa.PrimaryKeyConstraint("code", "report_date", name=f"pk_{table_name}"),
        schema=SCHEMA,
        comment=comment,
    )


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS finance")

    _create_if_missing(
        "balance_sheet",
        [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("pub_date", sa.Date(), nullable=True, comment="披露日"),
            sa.Column("total_assets", sa.Numeric(), nullable=True, comment="总资产"),
            sa.Column("current_assets", sa.Numeric(), nullable=True, comment="流动资产"),
            sa.Column("fixed_assets", sa.Numeric(), nullable=True, comment="固定资产"),
            sa.Column("cash_and_equivalents", sa.Numeric(), nullable=True, comment="货币资金"),
            sa.Column("total_liabilities", sa.Numeric(), nullable=True, comment="总负债"),
            sa.Column("current_liabilities", sa.Numeric(), nullable=True, comment="流动负债"),
            sa.Column("long_term_liabilities", sa.Numeric(), nullable=True, comment="长期负债"),
            sa.Column("shareholders_equity", sa.Numeric(), nullable=True, comment="股东权益"),
            sa.Column("minority_interest", sa.Numeric(), nullable=True, comment="少数股东权益"),
            *_timestamps(),
        ],
        comment="资产负债表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    )

    _create_if_missing(
        "income_statement",
        [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("pub_date", sa.Date(), nullable=True, comment="披露日"),
            sa.Column("revenue", sa.Numeric(), nullable=True, comment="营业总收入"),
            sa.Column("operating_revenue", sa.Numeric(), nullable=True, comment="营业收入"),
            sa.Column("interest_income", sa.Numeric(), nullable=True, comment="利息收入"),
            sa.Column("fee_income", sa.Numeric(), nullable=True, comment="手续费收入"),
            sa.Column("operating_cost", sa.Numeric(), nullable=True, comment="营业成本"),
            sa.Column("operating_expense", sa.Numeric(), nullable=True, comment="营业费用"),
            sa.Column("interest_expense", sa.Numeric(), nullable=True, comment="利息支出"),
            sa.Column("gross_profit", sa.Numeric(), nullable=True, comment="毛利润"),
            sa.Column("operating_profit", sa.Numeric(), nullable=True, comment="营业利润"),
            sa.Column("net_profit", sa.Numeric(), nullable=True, comment="净利润"),
            sa.Column("net_profit_parent", sa.Numeric(), nullable=True, comment="归母净利润"),
            sa.Column("eps", sa.Numeric(precision=10, scale=4), nullable=True, comment="每股收益"),
            *_timestamps(),
        ],
        comment="利润表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    )

    _create_if_missing(
        "cash_flow",
        [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("pub_date", sa.Date(), nullable=True, comment="披露日"),
            sa.Column("operating_cash_flow", sa.Numeric(), nullable=True, comment="经营活动现金流"),
            sa.Column("investing_cash_flow", sa.Numeric(), nullable=True, comment="投资活动现金流"),
            sa.Column("financing_cash_flow", sa.Numeric(), nullable=True, comment="筹资活动现金流"),
            sa.Column("net_cash_flow", sa.Numeric(), nullable=True, comment="现金净增加额"),
            sa.Column("cash_equivalents_end", sa.Numeric(), nullable=True, comment="期末现金等价物"),
            *_timestamps(),
        ],
        comment="现金流量表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    )

    _create_if_missing(
        "quarterly_report",
        [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("eps", sa.Numeric(precision=20, scale=4), nullable=True, comment="每股收益"),
            sa.Column(
                "roe", sa.Numeric(precision=20, scale=4), nullable=True, comment="净资产收益率(%)"
            ),
            sa.Column(
                "revenue", sa.Numeric(), nullable=True, comment="营业收入(年初至今累计)"
            ),
            sa.Column(
                "revenue_yoy",
                sa.Numeric(precision=20, scale=4),
                nullable=True,
                comment="营收同比(%)",
            ),
            sa.Column(
                "net_profit", sa.Numeric(), nullable=True, comment="净利润(年初至今累计)"
            ),
            sa.Column(
                "net_profit_yoy",
                sa.Numeric(precision=20, scale=4),
                nullable=True,
                comment="净利同比(%)",
            ),
            *_timestamps(),
        ],
        comment="季度业绩快报；PK (code, report_date)，ingestion upsert_rows 只增不删。",
    )


def downgrade() -> None:
    for table_name in reversed(TABLES):
        if _table_exists(table_name):
            op.drop_table(table_name, schema=SCHEMA)
