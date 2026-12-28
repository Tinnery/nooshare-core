"""Infrastructure adapters: PostgreSQL access and data loading.

只读 market.* 与 indicators.*（L0-2 数据单向流动），产物写 strategy.*。
"""
import logging
import os
from contextlib import contextmanager
from io import StringIO
from typing import Optional

import pandas as pd
import psycopg2


log = logging.getLogger(__name__)


@contextmanager
def get_connection():
    """PostgreSQL connection context manager."""
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        conn = psycopg2.connect(database_url)
    else:
        host = os.getenv("PG_HOST") or os.getenv("PGHOST") or "127.0.0.1"
        port = int(os.getenv("PG_PORT") or os.getenv("PGPORT") or "5432")
        user = os.getenv("PG_USER") or os.getenv("PGUSER") or "travis"
        password = os.getenv("PG_PASSWORD") or os.getenv("PGPASSWORD") or ""
        dbname = os.getenv("PG_DATABASE") or os.getenv("PGDATABASE") or "nooshare_dev"
        sslmode = os.getenv("PG_SSLMODE", "prefer")
        conn = psycopg2.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            dbname=dbname,
            sslmode=sslmode,
        )
    try:
        yield conn
    finally:
        conn.close()


def execute_sql(sql: str, params: Optional[tuple] = None, fetch: bool = False):
    """Execute SQL statement."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            if fetch:
                return cur.fetchall()
            conn.commit()


def read_sql(query: str, params: Optional[tuple] = None) -> pd.DataFrame:
    """Read SQL query into DataFrame."""
    with get_connection() as conn:
        return pd.read_sql(query, conn, params=params)


def copy_upsert(df: pd.DataFrame, schema: str, table: str):
    """COPY + temp table upsert. 沿用矩阵既有模式（indicators / base）。"""
    if df.empty:
        return
    temp_table = f"_temp_{table}"
    columns = list(df.columns)
    col_str = ", ".join(columns)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {temp_table}")
            cur.execute(f"""
                CREATE TEMP TABLE {temp_table} AS
                SELECT {col_str} FROM {schema}.{table} WHERE FALSE
            """)
            buf = StringIO()
            df.to_csv(buf, sep="\t", header=False, index=False, na_rep="\\N")
            buf.seek(0)
            cur.copy_from(buf, temp_table, null="\\N")

            cur.execute(
                "SELECT a.attname FROM pg_index i "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = '%s.%s'::regclass AND i.indisprimary" % (schema, table)
            )
            pk_cols = [row[0] for row in cur.fetchall()]
            pk_str = ", ".join(pk_cols)
            update_str = ", ".join(
                f"{c} = EXCLUDED.{c}" for c in columns if c not in pk_cols
            )
            cur.execute(
                f"INSERT INTO {schema}.{table} ({col_str}) "
                f"SELECT {col_str} FROM {temp_table} "
                f"ON CONFLICT ({pk_str}) DO UPDATE SET {update_str}"
            )
            cur.execute(f"DROP TABLE IF EXISTS {temp_table}")
        conn.commit()


def ensure_schema() -> None:
    """创建 strategy schema 与产物表（幂等，沿用 pipeline_run 台账模式）。"""
    sql = """
    CREATE SCHEMA IF NOT EXISTS strategy;

    CREATE TABLE IF NOT EXISTS strategy.backtest_run (
        run_id      TEXT PRIMARY KEY,
        started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        code_commit TEXT,
        params      JSONB NOT NULL,
        status      TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS strategy.trade_log (
        run_id       TEXT NOT NULL,
        trade_id     TEXT NOT NULL,
        symbol       TEXT NOT NULL,
        signal_date  INTEGER NOT NULL,
        entry_date   INTEGER NOT NULL,
        entry_price  DOUBLE PRECISION NOT NULL,
        exit_date    INTEGER,
        exit_price   DOUBLE PRECISION,
        exit_reason  TEXT,
        holding_days INTEGER,
        ret_net      DOUBLE PRECISION,
        PRIMARY KEY (run_id, trade_id)
    );

    CREATE TABLE IF NOT EXISTS strategy.equity_curve (
        run_id        TEXT NOT NULL,
        date          INTEGER NOT NULL,
        n_open        INTEGER NOT NULL,
        portfolio_ret DOUBLE PRECISION,
        equity        DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (run_id, date)
    );

    CREATE TABLE IF NOT EXISTS strategy.perf_summary (
        run_id            TEXT PRIMARY KEY REFERENCES strategy.backtest_run(run_id),
        total_return      DOUBLE PRECISION,
        annual_return     DOUBLE PRECISION,
        sharpe            DOUBLE PRECISION,
        max_drawdown      DOUBLE PRECISION,
        calmar            DOUBLE PRECISION,
        win_rate          DOUBLE PRECISION,
        n_trades          INTEGER,
        avg_holding_days  DOUBLE PRECISION,
        params            JSONB
    );

    CREATE INDEX IF NOT EXISTS idx_trade_log_symbol ON strategy.trade_log(run_id, symbol);
    """
    execute_sql(sql)
    log.info("strategy schema 已就绪")
