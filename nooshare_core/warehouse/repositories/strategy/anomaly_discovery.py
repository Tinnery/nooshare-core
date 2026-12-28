"""PostgreSQL queries for strategy_lab.candidate_event anomaly discovery."""

from __future__ import annotations

from datetime import date

import pandas as pd
from psycopg2.extras import execute_values

from nooshare_core.warehouse.database import legacy_strategy as db


def read_indicator_anomalies(
    *,
    period: int,
    zscore_col: str,
    comparison: str,
    threshold: float,
    start_date: int,
    end_date: int,
    limit: int | None,
) -> pd.DataFrame:
    lim = f"LIMIT {int(limit)}" if limit else ""
    sql = f"""
    SELECT l.exchange_code || l.symbol_code AS symbol, 
           lz.trade_date AS signal_date, 
           lz.{zscore_col} AS zscore_value
    FROM indicators.listing_zscore lz
    JOIN market.listing l ON lz.listing_id = l.listing_id
    WHERE lz.period = %s 
      AND lz.{zscore_col} {comparison} %s
      AND lz.trade_date BETWEEN %s AND %s
    ORDER BY lz.trade_date, symbol
    {lim}
    """
    return db.read_sql(sql, (period, threshold, start_date, end_date))


def upsert_candidate_event_rows(rows: list[tuple]) -> None:
    sql = """
    INSERT INTO strategy_lab.candidate_event
        (event_id, symbol, signal_date, asset_class, feature_name, period,
         zscore_value, threshold, direction, factor_set_id, market_source_id,
         indicator_build_id, known_at_cutoff)
    VALUES %s
    ON CONFLICT (symbol, signal_date, feature_name, period, factor_set_id)
    DO UPDATE SET
        zscore_value = EXCLUDED.zscore_value,
        threshold = EXCLUDED.threshold
    """
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, sql, rows, page_size=1000)
        conn.commit()


def read_candidate_events(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    status: str | None = None,
) -> pd.DataFrame:
    where, args = [], []
    if start_date:
        where.append("signal_date >= %s")
        args.append(start_date)
    if end_date:
        where.append("signal_date <= %s")
        args.append(end_date)
    if status:
        where.append("status = %s")
        args.append(status)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return db.read_sql(
        "SELECT * FROM strategy_lab.candidate_event" + clause + " ORDER BY signal_date, symbol",
        tuple(args),
    )
