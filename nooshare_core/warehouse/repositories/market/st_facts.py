"""Read-only PostgreSQL access to historical ST market facts."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date

import psycopg


def read_st_fact_rows(
    db_url: str,
    listing_ids: Sequence[uuid.UUID],
    start_date: date,
    end_date: date,
) -> tuple[list[tuple], list[tuple]]:
    ids = list(listing_ids)
    with psycopg.connect(db_url) as conn:
        listing_rows = conn.execute(
            "SELECT listing_id::text, asset_class, exchange_code "
            "FROM market.listing WHERE listing_id = ANY(%s)",
            (ids,),
        ).fetchall()
        st_rows = conn.execute(
            """
            SELECT listing_id::text, effective_from, effective_to
            FROM market.listing_risk_status
            WHERE listing_id = ANY(%s)
              AND risk_status_code = 'ST'
              AND effective_from <= %s
              AND (effective_to IS NULL OR effective_to >= %s)
            ORDER BY listing_id, effective_from
            """,
            (ids, end_date, start_date),
        ).fetchall()
    return listing_rows, st_rows


__all__ = ["read_st_fact_rows"]
