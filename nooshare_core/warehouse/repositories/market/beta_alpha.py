"""Read-only PostgreSQL queries for the beta-alpha signal filter."""

from __future__ import annotations

import pandas as pd

from nooshare_core.warehouse.database.legacy_strategy import read_sql


def read_stock_close(symbol: str, start_date: int, end_date: int) -> pd.DataFrame:
    return read_sql(
        """
        SELECT db.trade_date AS date, db.close
        FROM market.daily_bar db
        JOIN market.listing l ON db.listing_id = l.listing_id
        WHERE (l.exchange_code || l.symbol_code) = %s
          AND db.trade_date >= %s
          AND db.trade_date <= %s
        ORDER BY db.trade_date
        """,
        (symbol, start_date, end_date),
    )


def read_benchmark_close(symbol: str, start_date: int, end_date: int) -> pd.DataFrame:
    return read_sql(
        """
        SELECT date, close
        FROM tong.index_daily
        WHERE symbol = %s
          AND date >= %s
          AND date <= %s
        ORDER BY date
        """,
        (symbol, start_date, end_date),
    )


def read_industry_names(stock_codes: list[str]) -> pd.DataFrame:
    if not stock_codes:
        return pd.DataFrame(columns=["stock_code", "industry_name"])
    return read_sql(
        """
        SELECT stock_code, industry_name
        FROM ju.industry
        WHERE source = 'zjw' AND stock_code = ANY(%s)
        """,
        (stock_codes,),
    )
