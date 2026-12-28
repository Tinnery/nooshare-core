"""Read-only PostgreSQL access to authoritative listing lifecycle facts."""

from __future__ import annotations

from datetime import date

import psycopg

SOURCE_FIELDS = (
    "listing_id",
    "exchange_code",
    "asset_class",
    "list_date",
    "delist_date",
)
SOURCE_PREDICATE = (
    "market.listing WHERE (list_date IS NULL OR list_date <= requested_end) "
    "AND (delist_date IS NULL OR delist_date >= requested_start)"
)
_SQL = f"""
SELECT {", ".join(SOURCE_FIELDS)}
FROM market.listing
WHERE (list_date IS NULL OR list_date <= %s)
  AND (delist_date IS NULL OR delist_date >= %s)
ORDER BY listing_id
"""


class ListingSourceUnavailableError(RuntimeError):
    """The authoritative Listing product could not be read."""


def read_listing_rows(
    db_url: str, start_date: date, end_date: date
) -> list[tuple]:
    try:
        with psycopg.connect(db_url) as conn:
            conn.read_only = True
            return conn.execute(_SQL, (end_date, start_date)).fetchall()
    except psycopg.Error as exc:
        raise ListingSourceUnavailableError(
            f"could not read market.listing for [{start_date}, {end_date}]: {exc}"
        ) from exc


__all__ = [
    "ListingSourceUnavailableError",
    "SOURCE_FIELDS",
    "SOURCE_PREDICATE",
    "read_listing_rows",
]
