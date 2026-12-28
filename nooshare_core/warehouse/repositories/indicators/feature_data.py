"""Read-only PostgreSQL access for published indicator feature products."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import psycopg


@dataclass(frozen=True)
class FeatureRowQuery:
    """Structured identifiers and bound values for one feature product read.

    Identifiers are supplied by Strategy from its closed allowlist; this module
    owns the SQL statement and transaction snapshot.
    """

    table: str
    column: str
    listing_ids: tuple[uuid.UUID, ...]
    start_date: date
    end_date: date
    period_column: str | None = None
    period: int | None = None
    status_column: str | None = None
    cpo_identity: tuple[uuid.UUID, str, str] | None = None


def read_feature_rows(
    db_url: str, queries: Sequence[FeatureRowQuery]
) -> list[list[tuple]]:
    """Read every query from one repeatable-read, read-only snapshot."""
    results: list[list[tuple]] = []
    with psycopg.connect(db_url) as conn:
        with conn.transaction():
            conn.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            for query in queries:
                period_clause = (
                    f"{query.period_column} = %(period)s AND "
                    if query.period_column
                    else ""
                )
                status_select = (
                    "" if query.status_column is None else f", {query.status_column}"
                )
                if query.cpo_identity is not None:
                    producer_run_id, feature_version, source_fingerprint = query.cpo_identity
                    from_clause = """
                        indicators.listing_change_point_features AS f
                        JOIN indicators.change_point_feature_run AS r
                          ON r.producer_run_id = f.producer_run_id
                    """
                    identity_clause = """
                          r.status = 'COMPLETE'
                      AND f.producer_run_id = %(producer_run_id)s
                      AND f.feature_version = %(feature_version)s
                      AND f.source_fingerprint = %(source_fingerprint)s
                      AND r.feature_version = %(feature_version)s
                      AND r.source_fingerprint = %(source_fingerprint)s
                      AND """
                    select_prefix = "f."
                    period_clause = ""
                    status_select = (
                        "" if query.status_column is None else f", f.{query.status_column}"
                    )
                else:
                    from_clause = query.table
                    identity_clause = ""
                    select_prefix = ""
                sql = f"""
                    SELECT {select_prefix}listing_id::text, {select_prefix}trade_date,
                           {select_prefix}{query.column}{status_select}
                    FROM {from_clause}
                    WHERE {identity_clause}{period_clause}
                          {select_prefix}trade_date BETWEEN %(start_date)s AND %(end_date)s
                      AND {select_prefix}listing_id = ANY(%(listing_ids)s)
                    ORDER BY {select_prefix}trade_date, {select_prefix}listing_id
                """
                params: dict[str, object] = {
                    "start_date": query.start_date,
                    "end_date": query.end_date,
                    "listing_ids": list(query.listing_ids),
                }
                if query.period_column:
                    params["period"] = query.period
                if query.cpo_identity is not None:
                    producer_run_id, feature_version, source_fingerprint = query.cpo_identity
                    params.update(
                        {
                            "producer_run_id": producer_run_id,
                            "feature_version": feature_version,
                            "source_fingerprint": source_fingerprint,
                        }
                    )
                results.append(conn.execute(sql, params).fetchall())
    return results


__all__ = ["FeatureRowQuery", "read_feature_rows"]
