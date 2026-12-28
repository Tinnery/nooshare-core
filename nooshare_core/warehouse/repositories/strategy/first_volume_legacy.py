"""PostgreSQL queries for the frozen legacy first-volume experiment path."""

from __future__ import annotations

from datetime import date
from typing import Optional

import pandas as pd

from nooshare_core.warehouse.database.legacy_strategy import get_connection, read_sql


def read_first_volume_candidates(
    *,
    volume_ratio_threshold: float,
    baseline_days: int,
    start_date: date,
    end_date: date,
    symbols: Optional[list[str]] = None,
) -> pd.DataFrame:
    sql = f"""
    WITH baseline AS (
        SELECT
            l.exchange_code || l.symbol_code AS symbol,
            db.trade_date AS date,
            db.volume_quantity AS volume,
            AVG(db.volume_quantity) OVER (
                PARTITION BY l.exchange_code || l.symbol_code
                ORDER BY db.trade_date
                ROWS BETWEEN {int(baseline_days)} PRECEDING AND 1 PRECEDING
            ) AS avg_volume_baseline
        FROM market.daily_bar db
        JOIN market.listing l ON db.listing_id = l.listing_id
        WHERE db.trade_date >= %s - {int(baseline_days)}
          AND db.trade_date <= %s
    """
    params: list = [start_date, end_date]
    if symbols:
        sql += " AND (l.exchange_code || l.symbol_code) = ANY(%s)"
        params.append(list(symbols))
    sql += """
    ),
    volume_ratio AS (
        SELECT
            symbol,
            date,
            volume,
            avg_volume_baseline,
            ROUND((volume / avg_volume_baseline)::numeric, 2) AS volume_ratio
        FROM baseline
        WHERE avg_volume_baseline > 0
          AND date >= %s
          AND date <= %s
    ),
    first_abnormal AS (
        SELECT DISTINCT ON (symbol)
            symbol,
            date AS signal_date,
            volume AS signal_volume,
            avg_volume_baseline AS baseline_volume,
            volume_ratio
        FROM volume_ratio
        WHERE volume_ratio >= %s
        ORDER BY symbol, date ASC
    )
    SELECT * FROM first_abnormal
    ORDER BY signal_date, symbol
    """
    params.extend([start_date, end_date, volume_ratio_threshold])
    return read_sql(sql, tuple(params))


_SAVE_SQL = """
INSERT INTO strategy_lab.first_volume_signal
    (signal_id, run_id, symbol, signal_date, volume_ratio,
     baseline_volume, signal_volume)
VALUES %s
ON CONFLICT (run_id, symbol, signal_date)
DO UPDATE SET
    volume_ratio = EXCLUDED.volume_ratio,
    baseline_volume = EXCLUDED.baseline_volume,
    signal_volume = EXCLUDED.signal_volume
"""

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS strategy_lab.first_volume_signal (
    signal_id UUID PRIMARY KEY,
    run_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal_date DATE NOT NULL,
    volume_ratio NUMERIC(10, 2) NOT NULL,
    baseline_volume BIGINT NOT NULL,
    signal_volume BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    UNIQUE(run_id, symbol, signal_date)
);
CREATE INDEX IF NOT EXISTS idx_first_volume_signal_run_id
    ON strategy_lab.first_volume_signal(run_id);
CREATE INDEX IF NOT EXISTS idx_first_volume_signal_symbol_date
    ON strategy_lab.first_volume_signal(symbol, signal_date);
COMMENT ON TABLE strategy_lab.first_volume_signal IS '首次放量信号表';
COMMENT ON COLUMN strategy_lab.first_volume_signal.volume_ratio IS '成交量/基准均量';
COMMENT ON COLUMN strategy_lab.first_volume_signal.baseline_volume IS '基准均量（10日均量）';
COMMENT ON COLUMN strategy_lab.first_volume_signal.signal_volume IS '信号日成交量';
"""


def save_first_volume_rows(rows: list[tuple]) -> None:
    from psycopg2.extras import execute_values

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_TABLE_SQL)
            if rows:
                execute_values(cur, _SAVE_SQL, rows, page_size=1000)
        conn.commit()


def compare_first_volume_signals(
    first_volume_run_id: str, zscore_run_id: str, lookback_days: int
) -> pd.DataFrame:
    sql = """
    WITH first_vol AS (
        SELECT symbol, signal_date, volume_ratio
        FROM strategy_lab.first_volume_signal
        WHERE run_id = %s
    ),
    zscore AS (
        SELECT symbol, signal_date, zscore_value
        FROM strategy_lab.signal
        WHERE run_id = %s
    )
    SELECT
        fv.symbol,
        fv.signal_date AS first_volume_date,
        z.signal_date AS zscore_date,
        (z.signal_date - fv.signal_date) AS days_earlier,
        z.zscore_value,
        fv.volume_ratio
    FROM first_vol fv
    LEFT JOIN zscore z ON fv.symbol = z.symbol
        AND z.signal_date >= fv.signal_date
        AND z.signal_date <= fv.signal_date + %s
    ORDER BY fv.signal_date, fv.symbol
    """
    return read_sql(sql, (first_volume_run_id, zscore_run_id, lookback_days))


__all__ = [
    "compare_first_volume_signals",
    "read_first_volume_candidates",
    "save_first_volume_rows",
]
