"""Research-source schemas and production shape parity.

Creates the four research-source schemas whose ORM models ship in
nooshare_warehouse but were never migrated (iwen / capital / cninfo /
finance) plus ju.valuation_daily, and aligns the frozen tong / ju shapes
with current production (nooshare_dev). All shape changes are additive
columns or type widenings, so monorepo producers that do not mention the
new columns keep working unchanged.

Shapes captured from nooshare_dev production DDL on 2026-12-26 under the
owner directive to bring the monorepo `nooshare` database to production
state. iwen.limit_up is the NOOSHARE_SPEC research data source.

Revision ID: 0020_research_sources
Revises: 0019_ju_schema
"""
from typing import Union

from alembic import op

revision: str = '0020_research_sources'
down_revision: Union[str, None] = '0019_ju_schema'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- research-source schemas (production shapes from nooshare_dev) ---
    op.execute("CREATE SCHEMA IF NOT EXISTS iwen")
    op.execute("CREATE SCHEMA IF NOT EXISTS capital")
    op.execute("CREATE SCHEMA IF NOT EXISTS cninfo")
    op.execute("CREATE SCHEMA IF NOT EXISTS finance")

    op.execute("""
        CREATE TABLE iwen.limit_up (
            stock_code text NOT NULL,
            trade_date date NOT NULL,
            latest_price numeric,
            change_pct numeric,
            limit_up_status text,
            limit_up_seal_amount numeric,
            limit_up_seal_volume numeric,
            first_limit_up_time text,
            continuous_days integer,
            limit_up_open_count integer,
            limit_up_reason text,
            days_boards text,
            circulating_market_cap numeric,
            seal_vol_ratio numeric,
            seal_cap_ratio numeric,
            final_limit_up_time text,
            limit_up_detail text,
            refreshed_at timestamp with time zone DEFAULT now(),
            stock_name text,
            limit_up_type text,
            market_type text,
            CONSTRAINT limit_up_pkey PRIMARY KEY (stock_code, trade_date)
        )
    """)

    op.execute("""
        CREATE TABLE capital.margin_trading (
            stock_code text NOT NULL,
            trade_date date NOT NULL,
            source_id text NOT NULL,
            fin_balance numeric,
            fin_buy_amount numeric,
            fin_repay_amount numeric,
            sec_balance numeric,
            sec_lend_qty numeric,
            sec_lend_amount numeric,
            sec_repay_amount numeric,
            observed_at timestamp with time zone DEFAULT now() NOT NULL,
            raw_ref bigint,
            quality smallint DEFAULT 100,
            effective_from date NOT NULL,
            effective_to date,
            is_current boolean DEFAULT true,
            row_hash text,
            CONSTRAINT margin_trading_pkey PRIMARY KEY (stock_code, trade_date, source_id)
        )
    """)
    op.execute("CREATE INDEX idx_margin_source ON capital.margin_trading USING btree (source_id)")
    op.execute("CREATE INDEX idx_margin_trade_date ON capital.margin_trading USING btree (trade_date)")

    op.execute("""
        CREATE TABLE cninfo.pub_date (
            stock_code text NOT NULL,
            period text NOT NULL,
            pub_date date NOT NULL,
            announcement_id text,
            announcement_title text,
            raw_ref text,
            observed_at timestamp with time zone DEFAULT now() NOT NULL,
            refreshed_at timestamp with time zone DEFAULT now() NOT NULL,
            CONSTRAINT pub_date_pkey PRIMARY KEY (stock_code, period)
        )
    """)
    op.execute("CREATE INDEX idx_cninfo_pub_date_date ON cninfo.pub_date USING btree (pub_date)")

    op.execute("""
        CREATE TABLE finance.balance_sheet (
            code character varying(20) NOT NULL,
            report_date date NOT NULL,
            pub_date date NOT NULL,
            total_assets numeric,
            fixed_assets numeric,
            total_liabilities numeric,
            shareholders_equity numeric,
            minority_interest numeric,
            created_at timestamp without time zone DEFAULT now(),
            updated_at timestamp without time zone DEFAULT now(),
            CONSTRAINT balance_sheet_pkey PRIMARY KEY (code, report_date)
        )
    """)
    op.execute("""
        CREATE TABLE finance.cash_flow (
            code character varying(20) NOT NULL,
            report_date date NOT NULL,
            pub_date date NOT NULL,
            operating_cash_flow numeric,
            investing_cash_flow numeric,
            financing_cash_flow numeric,
            net_cash_flow numeric,
            created_at timestamp without time zone DEFAULT now(),
            updated_at timestamp without time zone DEFAULT now(),
            CONSTRAINT cash_flow_pkey PRIMARY KEY (code, report_date)
        )
    """)
    op.execute("""
        CREATE TABLE finance.income_statement (
            code character varying(20) NOT NULL,
            report_date date NOT NULL,
            pub_date date NOT NULL,
            revenue numeric,
            interest_income numeric,
            fee_income numeric,
            operating_cost numeric,
            interest_expense numeric,
            operating_profit numeric,
            net_profit numeric,
            net_profit_parent numeric,
            eps numeric,
            created_at timestamp without time zone DEFAULT now(),
            updated_at timestamp without time zone DEFAULT now(),
            CONSTRAINT income_statement_pkey PRIMARY KEY (code, report_date)
        )
    """)
    op.execute("""
        CREATE TABLE finance.quarterly_report (
            code character varying(12) NOT NULL,
            report_date date NOT NULL,
            eps numeric(20,4),
            roe numeric(20,4),
            revenue numeric,
            revenue_yoy numeric(20,4),
            net_profit numeric,
            net_profit_yoy numeric(20,4),
            created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
            updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT quarterly_report_pkey PRIMARY KEY (code, report_date)
        )
    """)
    op.execute("CREATE INDEX idx_quarterly_code ON finance.quarterly_report USING btree (code)")

    # --- ju.valuation_daily: production-only daily valuation series ---
    op.execute("""
        CREATE TABLE ju.valuation_daily (
            stock_code text NOT NULL,
            trade_date date NOT NULL,
            pe_ratio numeric,
            pb_ratio numeric,
            ps_ratio numeric,
            pcf_ratio numeric,
            turnover_ratio numeric,
            capitalization numeric,
            circulating_market_cap numeric,
            market_cap numeric,
            pe_ratio_lyr numeric,
            refreshed_at timestamp with time zone DEFAULT now(),
            CONSTRAINT valuation_daily_pkey PRIMARY KEY (stock_code, trade_date)
        )
    """)

    # --- shape parity with production (additive / widening only) ---
    op.execute("ALTER TABLE tong.gbbq ADD COLUMN IF NOT EXISTS pub_date date")
    op.execute("ALTER TABLE tong.gbbq ADD COLUMN IF NOT EXISTS record_ordinal integer")
    op.execute("ALTER TABLE tong.gbbq_quarantine ADD COLUMN IF NOT EXISTS record_ordinal integer")
    op.execute("ALTER TABLE tong.g4tic_tick_ingest_manifest ALTER COLUMN input_record_count TYPE bigint")
    op.execute("ALTER TABLE ju.trading_day ALTER COLUMN refreshed_at TYPE timestamp with time zone")


def downgrade() -> None:
    # Type reversions are potentially lossy (bigint->integer, timestamptz->date).
    op.execute("ALTER TABLE ju.trading_day ALTER COLUMN refreshed_at TYPE date USING refreshed_at::date")
    op.execute("ALTER TABLE tong.g4tic_tick_ingest_manifest ALTER COLUMN input_record_count TYPE integer USING input_record_count::integer")
    op.execute("ALTER TABLE tong.gbbq_quarantine DROP COLUMN IF EXISTS record_ordinal")
    op.execute("ALTER TABLE tong.gbbq DROP COLUMN IF EXISTS record_ordinal")
    op.execute("ALTER TABLE tong.gbbq DROP COLUMN IF EXISTS pub_date")
    op.execute("DROP TABLE IF EXISTS ju.valuation_daily")
    op.execute("DROP SCHEMA IF EXISTS finance CASCADE")
    op.execute("DROP SCHEMA IF EXISTS cninfo CASCADE")
    op.execute("DROP SCHEMA IF EXISTS capital CASCADE")
    op.execute("DROP SCHEMA IF EXISTS iwen CASCADE")
