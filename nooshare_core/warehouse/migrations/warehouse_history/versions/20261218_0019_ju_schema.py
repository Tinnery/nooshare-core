"""ju.* current schema: eighteen source-native tables under transferred Warehouse DDL authority.

Revision ID: 0019_ju_schema
Revises: 0018_eval_window
Create Date: 2026-12-18

The 2026-12-18 DDL handover from nooshare-ingestion InitSchema() makes Warehouse
the physical migration owner for ju.*. This revision freezes the currently
registered 18-table ORM contract. It does not create iwen/finance/capital/
cninfo objects and it does not drop the ju schema on downgrade.
"""

from typing import Sequence, Union

from alembic import op

revision: str = '0019_ju_schema'
down_revision: Union[str, None] = '0018_eval_window'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (
    'stocks',
    'indices',
    'funds',
    'trading_day',
    'pub_date',
    'limit_ratio',
    'st_period',
    'paused_period',
    'valuation',
    'report_period',
    'name_history',
    'adj_factor',
    'income',
    'balance',
    'cashflow',
    'index_member',
    'industry',
    'dividend',
)

_CREATE = (
    'CREATE SCHEMA IF NOT EXISTS ju',
    """
    CREATE TABLE IF NOT EXISTS ju.stocks (
        stock_code TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        exchange TEXT,
        start_date DATE,
        end_date DATE,
        refreshed_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.indices (
        index_code TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        refreshed_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.funds (
        fund_code TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        type TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        refreshed_at TIMESTAMPTZ DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.trading_day (
        trade_date DATE PRIMARY KEY,
        is_trading_day BOOLEAN,
        refreshed_at DATE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.pub_date (
        stock_code TEXT NOT NULL,
        period TEXT NOT NULL,
        pub_date DATE,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, period)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.limit_ratio (
        stock_code TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        limit_ratio NUMERIC,
        is_current BOOLEAN DEFAULT false,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, start_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.st_period (
        stock_code TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        is_current BOOLEAN DEFAULT false,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, start_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.paused_period (
        stock_code TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, start_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.valuation (
        stock_code TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        capitalization NUMERIC,
        circulating_cap NUMERIC,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, start_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.report_period (
        stock_code TEXT NOT NULL,
        year TEXT NOT NULL,
        quarter TEXT NOT NULL,
        name TEXT,
        date DATE NOT NULL,
        keyword TEXT,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, year, quarter)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.name_history (
        stock_code TEXT NOT NULL,
        org_name TEXT,
        new_name TEXT NOT NULL,
        start_date DATE,
        pub_date DATE,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, start_date, new_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.adj_factor (
        stock_code TEXT NOT NULL,
        start_date DATE,
        end_date DATE,
        factor NUMERIC,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, start_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.income (
        stock_code TEXT NOT NULL,
        stat_date DATE NOT NULL,
        pub_date DATE,
        operating_revenue NUMERIC,
        operating_cost NUMERIC,
        operating_profit NUMERIC,
        net_profit NUMERIC,
        np_parent_company_owners NUMERIC,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, stat_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.balance (
        stock_code TEXT NOT NULL,
        stat_date DATE NOT NULL,
        pub_date DATE,
        total_assets NUMERIC,
        total_liability NUMERIC,
        total_owner_equities NUMERIC,
        cash_equivalents NUMERIC,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, stat_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.cashflow (
        stock_code TEXT NOT NULL,
        stat_date DATE NOT NULL,
        pub_date DATE,
        net_operate_cash_flow NUMERIC,
        net_invest_cash_flow NUMERIC,
        net_finance_cash_flow NUMERIC,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, stat_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.index_member (
        index_code TEXT NOT NULL,
        stock_code TEXT NOT NULL,
        snapshot_date DATE NOT NULL,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (index_code, stock_code, snapshot_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.industry (
        stock_code TEXT NOT NULL,
        industry_code TEXT,
        industry_name TEXT,
        source TEXT,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ju.dividend (
        stock_code TEXT NOT NULL,
        report_date DATE NOT NULL,
        bonus_amount_rmb NUMERIC,
        refreshed_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (stock_code, report_date)
    )
    """,
)


def upgrade() -> None:
    for statement in _CREATE:
        op.execute(statement)


def downgrade() -> None:
    # Drop only the eighteen ju tables owned by this revision. Preserve the
    # schema namespace and any unrelated objects that might have been added later.
    for table in reversed(TABLES):
        op.execute(f'DROP TABLE IF EXISTS ju.{table} CASCADE')
