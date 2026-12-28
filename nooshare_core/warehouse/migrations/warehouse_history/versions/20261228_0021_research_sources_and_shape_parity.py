"""Align owned schemas with the merged nooshare-core ORM contract.

Revision ID: 0021_core_shape_parity
Revises: 0020_cpo_event_evaluation
Create Date: 2026-12-28

Adds the production parity shape preserved from nooshare-core: ju.valuation_daily,
timestamptz on ju.trading_day.refreshed_at, record-ordinal primary-key components
on the GBBQ tables, and BIGINT input_record_count on the g4tic manifest.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0021_core_shape_parity"
down_revision: Union[str, None] = "0020_cpo_event_evaluation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS ju.valuation_daily (
            stock_code TEXT NOT NULL,
            trade_date DATE NOT NULL,
            pe_ratio NUMERIC,
            pb_ratio NUMERIC,
            ps_ratio NUMERIC,
            pcf_ratio NUMERIC,
            turnover_ratio NUMERIC,
            capitalization NUMERIC,
            circulating_market_cap NUMERIC,
            market_cap NUMERIC,
            pe_ratio_lyr NUMERIC,
            refreshed_at TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (stock_code, trade_date)
        )
        """
    )
    op.execute(
        "ALTER TABLE ju.trading_day "
        "ALTER COLUMN refreshed_at TYPE TIMESTAMPTZ "
        "USING refreshed_at::timestamp with time zone"
    )
    op.execute(
        "ALTER TABLE tong.g4tic_tick_ingest_manifest "
        "ALTER COLUMN input_record_count TYPE BIGINT"
    )
    op.execute("ALTER TABLE tong.gbbq ADD COLUMN IF NOT EXISTS pub_date DATE")
    op.execute("ALTER TABLE tong.gbbq ADD COLUMN IF NOT EXISTS record_ordinal INTEGER")
    op.execute("UPDATE tong.gbbq SET record_ordinal = 0 WHERE record_ordinal IS NULL")
    op.execute("ALTER TABLE tong.gbbq ALTER COLUMN record_ordinal SET NOT NULL")
    op.execute("ALTER TABLE tong.gbbq DROP CONSTRAINT IF EXISTS pk_gbbq")
    op.execute(
        "ALTER TABLE tong.gbbq ADD CONSTRAINT pk_gbbq "
        "PRIMARY KEY (symbol, date, category, source, record_ordinal)"
    )
    op.execute("ALTER TABLE tong.gbbq_quarantine ADD COLUMN IF NOT EXISTS record_ordinal INTEGER")
    op.execute(
        "UPDATE tong.gbbq_quarantine SET record_ordinal = 0 "
        "WHERE record_ordinal IS NULL"
    )
    op.execute("ALTER TABLE tong.gbbq_quarantine ALTER COLUMN record_ordinal SET NOT NULL")
    op.execute("ALTER TABLE tong.gbbq_quarantine DROP CONSTRAINT IF EXISTS pk_gbbq_quarantine")
    op.execute(
        "ALTER TABLE tong.gbbq_quarantine ADD CONSTRAINT pk_gbbq_quarantine "
        "PRIMARY KEY (reason, stock_code, category, date, record_ordinal)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE tong.gbbq_quarantine DROP CONSTRAINT IF EXISTS pk_gbbq_quarantine")
    op.execute(
        "ALTER TABLE tong.gbbq_quarantine ADD CONSTRAINT pk_gbbq_quarantine "
        "PRIMARY KEY (reason, stock_code, category)"
    )
    op.execute("ALTER TABLE tong.gbbq_quarantine DROP COLUMN IF EXISTS record_ordinal")
    op.execute("ALTER TABLE tong.gbbq DROP CONSTRAINT IF EXISTS pk_gbbq")
    op.execute(
        "ALTER TABLE tong.gbbq ADD CONSTRAINT pk_gbbq "
        "PRIMARY KEY (symbol, date, category, source)"
    )
    op.execute("ALTER TABLE tong.gbbq DROP COLUMN IF EXISTS record_ordinal")
    op.execute("ALTER TABLE tong.gbbq DROP COLUMN IF EXISTS pub_date")
    op.execute(
        "ALTER TABLE tong.g4tic_tick_ingest_manifest "
        "ALTER COLUMN input_record_count TYPE INTEGER"
    )
    op.execute(
        "ALTER TABLE ju.trading_day "
        "ALTER COLUMN refreshed_at TYPE DATE "
        "USING refreshed_at::date"
    )
    op.execute("DROP TABLE IF EXISTS ju.valuation_daily CASCADE")
