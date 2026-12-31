"""Query-order contracts for large historical market and feature reads."""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from nooshare_core.warehouse.repositories.backtest.market_data import (
    SOURCE_HFQ,
    SOURCE_RAW,
    _MULTI_SQL,
)
from nooshare_core.warehouse.repositories.indicators.feature_data import (
    FeatureRowQuery,
    read_feature_rows,
)


@pytest.mark.parametrize("source_product", [SOURCE_HFQ, SOURCE_RAW])
def test_multi_market_history_query_uses_composite_index_order(source_product):
    sql = " ".join(_MULTI_SQL[source_product].split())

    assert "ORDER BY listing_id, trade_date" in sql
    assert "ORDER BY trade_date, listing_id" not in sql


def test_feature_history_query_uses_listing_date_order():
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
    assert "ORDER BY listing_id, trade_date" in sql
    assert "ORDER BY trade_date, listing_id" not in sql
