"""Tong current schema: ten source-native tables under transferred Warehouse DDL authority.

Revision ID: 0016_tong_schema
Revises: 0015_signal_selection
Create Date: 2026-12-16

The 2026-12-16 DDL handover from nooshare-tong-legacy makes Warehouse the
physical migration owner for tong.*. This revision freezes the currently
registered 10-table ORM contract. It does not create ju/iwen/finance/capital/
cninfo objects and it does not drop the tong schema on downgrade.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0016_tong_schema"
down_revision: Union[str, None] = "0015_signal_selection"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (
    "stock_daily",
    "index_daily",
    "etf_daily",
    "daily_ingest_manifest",
    "gbbq",
    "symbol_meta",
    "gbbq_quarantine",
    "g4tic_tick_record",
    "g4tic_tick",
    "g4tic_tick_ingest_manifest",
)

_CREATE = (
    "CREATE SCHEMA IF NOT EXISTS tong",
    """
    CREATE TABLE IF NOT EXISTS tong.stock_daily (
        symbol TEXT NOT NULL,
        date INTEGER NOT NULL,
        open NUMERIC(12,4) NOT NULL,
        high NUMERIC(12,4) NOT NULL,
        low NUMERIC(12,4) NOT NULL,
        close NUMERIC(12,4) NOT NULL,
        volume NUMERIC(20,2) NOT NULL,
        amount NUMERIC(20,2) NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx',
        price_divisor SMALLINT NOT NULL DEFAULT 100,
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_stock_daily PRIMARY KEY (symbol, date, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.index_daily (
        symbol TEXT NOT NULL,
        date INTEGER NOT NULL,
        open NUMERIC(12,4) NOT NULL,
        high NUMERIC(12,4) NOT NULL,
        low NUMERIC(12,4) NOT NULL,
        close NUMERIC(12,4) NOT NULL,
        volume NUMERIC(20,2) NOT NULL,
        amount NUMERIC(20,2) NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx',
        price_divisor SMALLINT NOT NULL DEFAULT 100,
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_index_daily PRIMARY KEY (symbol, date, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.etf_daily (
        symbol TEXT NOT NULL,
        date INTEGER NOT NULL,
        open NUMERIC(12,4) NOT NULL,
        high NUMERIC(12,4) NOT NULL,
        low NUMERIC(12,4) NOT NULL,
        close NUMERIC(12,4) NOT NULL,
        volume NUMERIC(20,2) NOT NULL,
        amount NUMERIC(20,2) NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx',
        price_divisor SMALLINT NOT NULL DEFAULT 1000,
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_etf_daily PRIMARY KEY (symbol, date, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.daily_ingest_manifest (
        batch_id TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx',
        hsjday_sha256 TEXT NOT NULL,
        gbbq_sha256 TEXT,
        source_object_identity TEXT NOT NULL,
        day_file_count INTEGER,
        parsed_record_count BIGINT,
        gbbq_record_count BIGINT,
        gbbq_quarantine_count INTEGER,
        persisted_counts JSONB,
        import_status TEXT NOT NULL,
        error_message TEXT,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        completed_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_daily_ingest_manifest PRIMARY KEY (batch_id, source),
        CONSTRAINT ck_daily_ingest_manifest_status_chk
            CHECK (import_status IN ('pending', 'running', 'completed', 'failed'))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_ingest_manifest_status
        ON tong.daily_ingest_manifest (import_status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_daily_ingest_manifest_hsjday_sha
        ON tong.daily_ingest_manifest (hsjday_sha256)
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.gbbq (
        symbol TEXT NOT NULL,
        stock_code TEXT NOT NULL,
        date INTEGER NOT NULL,
        category INTEGER NOT NULL,
        c1 NUMERIC(12,4),
        c2 NUMERIC(12,4),
        c3 NUMERIC(12,4),
        c4 NUMERIC(12,4),
        source TEXT NOT NULL DEFAULT 'tdx',
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        raw_market SMALLINT NOT NULL DEFAULT 0,
        raw_record BYTEA NOT NULL DEFAULT '\\x'::bytea,
        CONSTRAINT pk_gbbq PRIMARY KEY (symbol, date, category, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.symbol_meta (
        symbol TEXT NOT NULL,
        class TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx',
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_symbol_meta PRIMARY KEY (symbol, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.gbbq_quarantine (
        reason TEXT NOT NULL,
        stock_code TEXT NOT NULL,
        raw_market SMALLINT NOT NULL DEFAULT 0,
        category INTEGER NOT NULL,
        date INTEGER NOT NULL,
        c1_bits INTEGER NOT NULL,
        c2_bits INTEGER NOT NULL,
        c3_bits INTEGER NOT NULL,
        c4_bits INTEGER NOT NULL,
        raw_record BYTEA NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx',
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_gbbq_quarantine PRIMARY KEY (reason, stock_code, category)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.g4tic_tick_record (
        date INTEGER NOT NULL,
        market SMALLINT NOT NULL,
        code TEXT NOT NULL,
        symbol TEXT NOT NULL,
        class TEXT NOT NULL,
        extra3 SMALLINT,
        header0 INTEGER NOT NULL DEFAULT 0,
        header1 INTEGER NOT NULL DEFAULT 0,
        header2 INTEGER NOT NULL DEFAULT 0,
        declared INTEGER NOT NULL,
        decoded INTEGER NOT NULL,
        decoded_bytes INTEGER NOT NULL,
        status TEXT NOT NULL,
        out_of_session INTEGER NOT NULL DEFAULT 0,
        halt_side_count INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT 'tdx_g4tic',
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_g4tic_tick_record PRIMARY KEY (date, market, code, source),
        CONSTRAINT ck_g4tic_tick_record_status_check CHECK (status IN ('decoded', 'empty')),
        CONSTRAINT ck_g4tic_tick_record_market_check CHECK (market BETWEEN 0 AND 2),
        CONSTRAINT ck_g4tic_tick_record_counts_check CHECK (decoded >= 0 AND decoded <= declared)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.g4tic_tick (
        date INTEGER NOT NULL,
        market SMALLINT NOT NULL,
        code TEXT NOT NULL,
        symbol TEXT NOT NULL,
        seq INTEGER NOT NULL,
        time_sec INTEGER NOT NULL,
        side SMALLINT NOT NULL,
        price_raw4 BIGINT NOT NULL,
        price NUMERIC(18,4) NOT NULL,
        volume BIGINT NOT NULL,
        count INTEGER NOT NULL,
        reserved INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT 'tdx_g4tic',
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_g4tic_tick PRIMARY KEY (date, market, code, seq, source),
        CONSTRAINT ck_g4tic_tick_market_check CHECK (market BETWEEN 0 AND 2),
        CONSTRAINT ck_g4tic_tick_side_check CHECK (side BETWEEN 0 AND 2),
        CONSTRAINT ck_g4tic_tick_seq_check CHECK (seq >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tong.g4tic_tick_ingest_manifest (
        trade_date INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT 'tdx_g4tic',
        source_object_identity TEXT NOT NULL,
        source_zip_sha256 TEXT,
        extracted_htc_sha256 TEXT NOT NULL,
        decoder_version TEXT NOT NULL,
        input_record_count INTEGER,
        decoded_tick_count BIGINT,
        persisted_tick_count BIGINT,
        import_status TEXT NOT NULL,
        error_message TEXT,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        completed_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT pk_g4tic_tick_ingest_manifest PRIMARY KEY (trade_date, source),
        CONSTRAINT ck_g4tic_tick_ingest_manifest_status_check
            CHECK (import_status IN ('pending', 'running', 'completed', 'failed')),
        CONSTRAINT ck_g4tic_tick_ingest_manifest_counts_check
            CHECK (decoded_tick_count IS NULL OR decoded_tick_count >= 0)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_g4tic_tick_ingest_manifest_status
        ON tong.g4tic_tick_ingest_manifest (import_status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_g4tic_tick_ingest_manifest_htc_sha
        ON tong.g4tic_tick_ingest_manifest (extracted_htc_sha256)
    """,
)


def upgrade() -> None:
    for statement in _CREATE:
        op.execute(statement)


def downgrade() -> None:
    # Drop only the ten Tong tables owned by this revision. Preserve the schema
    # namespace and any unrelated objects that might have been added later.
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS tong.{table} CASCADE")
