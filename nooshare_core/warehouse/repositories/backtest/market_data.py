"""Raw PostgreSQL reads for Backtest historical market inputs."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from datetime import date

import psycopg

from nooshare_core.warehouse.repositories.read_diagnostics import (
    diagnostics_enabled,
    emit_read_diagnostic,
    read_connection_identity,
)

SOURCE_HFQ = "market.daily_bar_hfq"
SOURCE_RAW = "market.daily_bar"

# Smaller batches reduce per-query server sort/result pressure while all
# batches continue to share one immutable REPEATABLE READ snapshot.
_LISTING_QUERY_BATCH_SIZE = 100

_SINGLE_SQL = {
    SOURCE_HFQ: """
        SELECT trade_date, open_price, high_price, low_price, close_price, volume_quantity
        FROM market.daily_bar_hfq
        WHERE listing_id = %s AND adjustment_method = 'HFQ'
          AND trade_date BETWEEN %s AND %s
        ORDER BY trade_date
    """,
    SOURCE_RAW: """
        SELECT trade_date, open_price, high_price, low_price, close_price, volume_quantity
        FROM market.daily_bar
        WHERE listing_id = %s AND trade_date BETWEEN %s AND %s
        ORDER BY trade_date
    """,
}

_MULTI_SQL = {
    SOURCE_HFQ: """
        SELECT listing_id::text, trade_date, open_price, high_price, low_price,
               close_price, volume_quantity
        FROM market.daily_bar_hfq
        WHERE listing_id = ANY(%s) AND adjustment_method = 'HFQ'
          AND trade_date BETWEEN %s AND %s
        ORDER BY listing_id, trade_date
    """,
    SOURCE_RAW: """
        SELECT listing_id::text, trade_date, open_price, high_price, low_price,
               close_price, volume_quantity
        FROM market.daily_bar
        WHERE listing_id = ANY(%s) AND trade_date BETWEEN %s AND %s
        ORDER BY listing_id, trade_date
    """,
}


class MarketDataUnavailableError(RuntimeError):
    """PostgreSQL market input could not be read."""


def known_source_products() -> tuple[str, ...]:
    return tuple(_SINGLE_SQL)


def read_daily_bar_rows(
    db_url: str,
    listing_id: uuid.UUID,
    source_product: str,
    start_date: date,
    end_date: date,
) -> list[tuple]:
    if source_product not in _SINGLE_SQL:
        raise ValueError(f"unsupported source_product {source_product!r}")
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            _SINGLE_SQL[source_product], (listing_id, start_date, end_date)
        ).fetchall()


def read_multi_bar_rows(
    db_url: str,
    listing_ids: Sequence[uuid.UUID],
    source_product: str,
    start_date: date,
    end_date: date,
) -> list[tuple]:
    if source_product not in _MULTI_SQL:
        raise ValueError(f"unsupported source_product {source_product!r}")
    ids = list(listing_ids)
    if not ids:
        return []

    rows: list[tuple] = []
    diagnostics = diagnostics_enabled()
    total_started = time.perf_counter()
    batch_count = (len(ids) + _LISTING_QUERY_BATCH_SIZE - 1) // _LISTING_QUERY_BATCH_SIZE
    with psycopg.connect(db_url) as conn:
        # All batches must observe the same immutable market snapshot. Without
        # REPEATABLE READ, rows inserted between batches could make one
        # StrategyRun fingerprint a mixture of database states.
        with conn.transaction():
            conn.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            identity = read_connection_identity(conn)
            if diagnostics:
                emit_read_diagnostic(
                    "market_read_started",
                    **identity,
                    table=source_product,
                    listing_count=len(ids),
                    batch_count=batch_count,
                    start_date=start_date,
                    end_date=end_date,
                    isolation="REPEATABLE READ",
                    read_only=True,
                )
            for batch_number, offset in enumerate(
                range(0, len(ids), _LISTING_QUERY_BATCH_SIZE), start=1
            ):
                batch = ids[offset : offset + _LISTING_QUERY_BATCH_SIZE]
                started = time.perf_counter()
                try:
                    batch_rows = conn.execute(
                        _MULTI_SQL[source_product],
                        (batch, start_date, end_date),
                    ).fetchall()
                except Exception as exc:  # noqa: BLE001 - preserve the original database error
                    if diagnostics:
                        emit_read_diagnostic(
                            "market_batch_failed",
                            **identity,
                            table=source_product,
                            batch_number=batch_number,
                            batch_count=batch_count,
                            listing_count=len(batch),
                            start_date=start_date,
                            end_date=end_date,
                            elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                            rows_collected_before_failure=len(rows),
                            exception_type=type(exc).__name__,
                            sqlstate=getattr(exc, "sqlstate", None),
                        )
                    raise
                rows.extend(batch_rows)
                if diagnostics:
                    emit_read_diagnostic(
                        "market_batch_completed",
                        **identity,
                        table=source_product,
                        batch_number=batch_number,
                        batch_count=batch_count,
                        listing_count=len(batch),
                        row_count=len(batch_rows),
                        elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                    )
    if diagnostics:
        emit_read_diagnostic(
            "market_read_completed",
            **identity,
            table=source_product,
            listing_count=len(ids),
            batch_count=batch_count,
            row_count=len(rows),
            elapsed_ms=round((time.perf_counter() - total_started) * 1000, 3),
        )
    return rows


def read_trading_calendar_rows(
    db_url: str, start_date: date, end_date: date
) -> list[tuple]:
    try:
        with psycopg.connect(db_url) as conn:
            return conn.execute(
                """
                SELECT trade_date FROM market.trading_calendar
                WHERE is_trading_day AND trade_date BETWEEN %s AND %s
                ORDER BY trade_date
                """,
                (start_date, end_date),
            ).fetchall()
    except psycopg.Error as exc:
        raise MarketDataUnavailableError(type(exc).__name__) from None


def read_listing_identity_rows(
    db_url: str,
    listing_ids: Sequence[uuid.UUID],
    start_date: date,
    end_date: date,
) -> tuple[list[tuple], list[tuple]]:
    ids = list(listing_ids)
    with psycopg.connect(db_url) as conn:
        identity_rows = conn.execute(
            """
            SELECT listing_id::text, exchange_code, symbol_code
            FROM market.listing
            WHERE listing_id = ANY(%s)
            """,
            (ids,),
        ).fetchall()
        st_rows = conn.execute(
            """
            SELECT listing_id::text, effective_from, effective_to
            FROM market.listing_risk_status
            WHERE listing_id = ANY(%s)
              AND effective_from <= %s
              AND (effective_to IS NULL OR effective_to >= %s)
            ORDER BY listing_id, effective_from
            """,
            (ids, end_date, start_date),
        ).fetchall()
    return identity_rows, st_rows


def read_trading_status_rows(
    db_url: str,
    listing_ids: Sequence[uuid.UUID],
    start_date: date,
    end_date: date,
) -> list[tuple]:
    ids = list(listing_ids)
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            """
            SELECT listing_id::text, effective_from, effective_to
            FROM market.listing_trading_status
            WHERE listing_id = ANY(%s)
              AND effective_from <= %s
              AND (effective_to IS NULL OR effective_to >= %s)
            ORDER BY listing_id, effective_from
            """,
            (ids, end_date, start_date),
        ).fetchall()
    return rows


def read_limit_rule_rows(
    db_url: str,
    listing_ids: Sequence[str],
    start_date: date,
    end_date: date,
) -> tuple[list[tuple], list[tuple]]:
    ids = list(listing_ids)
    with psycopg.connect(db_url) as conn:
        rows = conn.execute(
            """
            SELECT listing_id::text, effective_from, effective_to,
                   limit_applies, limit_ratio
            FROM market.listing_price_limit
            WHERE listing_id = ANY(%s)
              AND effective_from <= %s
              AND (effective_to IS NULL OR effective_to >= %s)
            ORDER BY listing_id, effective_from
            """,
            (ids, end_date, start_date),
        ).fetchall()
        listing_rows = conn.execute(
            """
            SELECT listing_id::text, list_date FROM market.listing
            WHERE listing_id = ANY(%s)
            """,
            (ids,),
        ).fetchall()
    return rows, listing_rows
