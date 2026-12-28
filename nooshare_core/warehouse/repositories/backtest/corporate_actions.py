"""Raw PostgreSQL read for market corporate-action facts."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date

import psycopg


def read_corporate_action_rows(
    db_url: str,
    listing_ids: Sequence[str],
    start_date: date,
    end_date: date,
) -> list[tuple]:
    ids = [uuid.UUID(x) for x in listing_ids]
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            """
            SELECT listing_id::text, effective_date, action_type_code,
                   cash_dividend_per_10, bonus_and_capitalization_per_10,
                   rights_shares_per_10, rights_price
            FROM market.corporate_action
            WHERE listing_id = ANY(%s)
              AND effective_date >= %s
              AND effective_date <= %s
            ORDER BY effective_date, listing_id, action_type_code
            """,
            (ids, start_date, end_date),
        ).fetchall()
