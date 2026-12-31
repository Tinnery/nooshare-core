"""Read-only PostgreSQL access for published indicator feature products."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import psycopg

from nooshare_core.warehouse.repositories.read_diagnostics import (
    diagnostics_enabled,
    emit_read_diagnostic,
    read_connection_identity,
)


# Smaller batches reduce per-query planner/sort/result pressure while all
# batches continue to share one immutable REPEATABLE READ snapshot.
_LISTING_QUERY_BATCH_SIZE = 100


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
    diagnostics = diagnostics_enabled()
    total_started = time.perf_counter()
    with psycopg.connect(db_url) as conn:
        with conn.transaction():
            conn.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            identity = read_connection_identity(conn)
            if diagnostics:
                emit_read_diagnostic(
                    "feature_read_started",
                    **identity,
                    query_count=len(queries),
                    isolation="REPEATABLE READ",
                    read_only=True,
                )
            for query_index, query in enumerate(queries, start=1):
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
                # FeatureSeries.from_rows canonicalizes observations in Python
                # by (trade_date, listing_id); this SQL sort is redundant and
                # can force a large server-side sort before returning the rows.
                sql = f"""
                    SELECT {select_prefix}listing_id::text, {select_prefix}trade_date,
                           {select_prefix}{query.column}{status_select}
                    FROM {from_clause}
                    WHERE {identity_clause}{period_clause}
                          {select_prefix}trade_date BETWEEN %(start_date)s AND %(end_date)s
                      AND {select_prefix}listing_id = ANY(%(listing_ids)s)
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

                rows: list[tuple] = []
                listing_ids = query.listing_ids
                batch_count = (
                    len(listing_ids) + _LISTING_QUERY_BATCH_SIZE - 1
                ) // _LISTING_QUERY_BATCH_SIZE
                for batch_number, offset in enumerate(
                    range(0, len(listing_ids), _LISTING_QUERY_BATCH_SIZE), start=1
                ):
                    batch_ids = listing_ids[offset : offset + _LISTING_QUERY_BATCH_SIZE]
                    batch_params = {
                        **params,
                        "listing_ids": list(batch_ids),
                    }
                    started = time.perf_counter()
                    try:
                        batch_rows = conn.execute(sql, batch_params).fetchall()
                    except Exception as exc:  # noqa: BLE001 - preserve the original database error
                        if diagnostics:
                            emit_read_diagnostic(
                                "feature_batch_failed",
                                **identity,
                                table=query.table,
                                column=query.column,
                                period=query.period,
                                query_index=query_index,
                                batch_number=batch_number,
                                batch_count=batch_count,
                                listing_count=len(batch_ids),
                                start_date=query.start_date,
                                end_date=query.end_date,
                                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                                exception_type=type(exc).__name__,
                                sqlstate=getattr(exc, "sqlstate", None),
                            )
                        raise
                    rows.extend(batch_rows)
                    if diagnostics:
                        emit_read_diagnostic(
                            "feature_batch_completed",
                            **identity,
                            table=query.table,
                            column=query.column,
                            period=query.period,
                            query_index=query_index,
                            batch_number=batch_number,
                            batch_count=batch_count,
                            listing_count=len(batch_ids),
                            row_count=len(batch_rows),
                            elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                        )
                results.append(rows)
                if diagnostics:
                    emit_read_diagnostic(
                        "feature_query_completed",
                        **identity,
                        table=query.table,
                        column=query.column,
                        period=query.period,
                        query_index=query_index,
                        listing_count=len(listing_ids),
                        row_count=len(rows),
                    )
    if diagnostics:
        emit_read_diagnostic(
            "feature_read_completed",
            **identity,
            query_count=len(queries),
            row_count=sum(len(item) for item in results),
            elapsed_ms=round((time.perf_counter() - total_started) * 1000, 3),
        )
    return results


__all__ = ["FeatureRowQuery", "read_feature_rows"]
