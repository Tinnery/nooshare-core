"""Query-order contracts for large historical market and feature reads."""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from nooshare_core.warehouse.repositories.backtest.market_data import (
    SOURCE_HFQ,
    SOURCE_RAW,
    _LISTING_QUERY_BATCH_SIZE as MARKET_LISTING_QUERY_BATCH_SIZE,
    _MULTI_SQL,
    read_multi_bar_rows,
)
from nooshare_core.warehouse.repositories.indicators.feature_data import (
    FeatureRowQuery,
    _LISTING_QUERY_BATCH_SIZE as FEATURE_LISTING_QUERY_BATCH_SIZE,
    read_feature_rows,
)


@pytest.mark.parametrize("source_product", [SOURCE_HFQ, SOURCE_RAW])
def test_multi_market_history_query_uses_composite_index_order(source_product):
    sql = " ".join(_MULTI_SQL[source_product].split())

    assert "ORDER BY listing_id, trade_date" in sql
    assert "ORDER BY trade_date, listing_id" not in sql


def test_feature_history_query_defers_canonical_order_to_python():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.transaction.return_value.__enter__.return_value = None
    connection.execute.return_value.fetchall.return_value = []
    query = FeatureRowQuery(
        table="indicators.listing_zscore",
        column="zscore_close",
        listing_ids=(uuid.UUID("00000000-0000-0000-0000-000000000001"),),
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        period_column="period",
        period=20,
    )

    with patch("psycopg.connect", return_value=connection):
        rows = read_feature_rows("postgresql://test", (query,))

    sql = " ".join(connection.execute.call_args_list[-1].args[0].split())
    assert rows == [[]]
    # FeatureSeries.from_rows performs stable canonical sorting after fetch.
    # Avoid an unnecessary PostgreSQL sort over the historical result.
    assert "ORDER BY" not in sql



def test_multi_market_reads_are_batched_in_one_repeatable_read_snapshot():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.transaction.return_value.__enter__.return_value = None
    connection.execute.return_value.fetchall.return_value = []
    listing_ids = tuple(uuid.UUID(int=index + 1) for index in range(
        MARKET_LISTING_QUERY_BATCH_SIZE + 1
    ))

    with patch("psycopg.connect", return_value=connection):
        rows = read_multi_bar_rows(
            "postgresql://test",
            listing_ids,
            SOURCE_HFQ,
            date(2023, 1, 1),
            date(2023, 12, 31),
        )

    assert rows == []
    assert connection.execute.call_count == 3  # isolation + two bounded reads
    isolation_sql = connection.execute.call_args_list[0].args[0]
    assert "REPEATABLE READ, READ ONLY" in isolation_sql
    first_batch = connection.execute.call_args_list[1].args[1][0]
    second_batch = connection.execute.call_args_list[2].args[1][0]
    assert len(first_batch) == MARKET_LISTING_QUERY_BATCH_SIZE
    assert len(second_batch) == 1
    assert len(first_batch) + len(second_batch) == len(listing_ids)


def test_feature_history_reads_are_batched_within_one_snapshot():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.transaction.return_value.__enter__.return_value = None
    connection.execute.return_value.fetchall.return_value = []
    listing_ids = tuple(
        uuid.UUID(int=index + 1)
        for index in range(FEATURE_LISTING_QUERY_BATCH_SIZE + 1)
    )
    query = FeatureRowQuery(
        table="indicators.listing_zscore",
        column="close_zscore",
        listing_ids=listing_ids,
        start_date=date(2023, 1, 1),
        end_date=date(2025, 12, 31),
        period_column="period",
        period=20,
    )

    with patch("psycopg.connect", return_value=connection):
        rows = read_feature_rows("postgresql://test", (query,))

    assert rows == [[]]
    assert connection.execute.call_count == 3  # isolation + two bounded reads
    isolation_sql = connection.execute.call_args_list[0].args[0]
    assert "REPEATABLE READ, READ ONLY" in isolation_sql
    first_batch = connection.execute.call_args_list[1].args[1]["listing_ids"]
    second_batch = connection.execute.call_args_list[2].args[1]["listing_ids"]
    assert len(first_batch) == FEATURE_LISTING_QUERY_BATCH_SIZE
    assert len(second_batch) == 1
    assert len(first_batch) + len(second_batch) == len(listing_ids)
