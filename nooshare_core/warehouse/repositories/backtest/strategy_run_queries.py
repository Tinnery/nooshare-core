"""Read-only PostgreSQL queries for StrategyRun data consumed by Backtest."""

from __future__ import annotations


import psycopg


def read_strategy_run_ref_row(db_url: str, strategy_run_id: str) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            """
            SELECT signal_dataset_schema_version,
                   signal_dataset_content_hash,
                   plugin_artifact_sha256,
                   strategy_repo_commit_hash,
                   contract_version,
                   plugin_id,
                   plugin_version
            FROM strategy_lab.strategy_run
            WHERE strategy_run_id = %s
            """,
            (strategy_run_id,),
        ).fetchone()


def read_strategy_run_params_row(db_url: str, strategy_run_id: str) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            "SELECT params FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (strategy_run_id,),
        ).fetchone()


def read_strategy_run_event_header_row(
    db_url: str, strategy_run_id: str
) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            """
            SELECT plugin_id, plugin_version, status, result_summary,
                   input_fingerprints, params, universe,
                   universe_dataset_id, experiment_id, variant_id,
                   strategy_repo_commit_hash, plugin_artifact_sha256,
                   contract_version
            FROM strategy_lab.strategy_run
            WHERE strategy_run_id = %s
            """,
            (strategy_run_id,),
        ).fetchone()


def read_universe_dataset_header_row(db_url: str, dataset_id: str) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            """
            SELECT definition_id, definition_version, definition_sha256,
                   start_date, end_date, temporal_semantics,
                   membership_content_hash, member_interval_count,
                   distinct_listing_count, builder_semantics_version,
                   exclusion_summary, source_fingerprints,
                   strategy_repo_commit_hash
            FROM strategy_lab.universe_dataset
            WHERE universe_dataset_id = %s
            """,
            (dataset_id,),
        ).fetchone()


def read_universe_membership_rows(db_url: str, dataset_id: str) -> list[tuple]:
    with psycopg.connect(db_url) as conn:
        return conn.execute(
            """
            SELECT listing_id::text, valid_from, valid_to_exclusive
            FROM strategy_lab.universe_membership
            WHERE universe_dataset_id = %s
            ORDER BY listing_id, valid_from
            """,
            (dataset_id,),
        ).fetchall()


def read_signal_dataset_bundle(
    db_url: str,
    strategy_run_id: str,
    *,
    v2_schema_version: str,
) -> tuple[tuple | None, list[tuple], list[tuple], list[tuple]]:
    """Read header and dataset rows from one connection/snapshot.

    Returns ``(head, rows, day_rows, selection_rows)``. Selection rows are
    read only when the header advertises the v2 schema version.
    """
    with psycopg.connect(db_url) as conn:
        head = conn.execute(
            """
            SELECT signal_dataset_schema_version,
                   signal_dataset_content_hash,
                   signal_dataset_row_count
            FROM strategy_lab.strategy_run
            WHERE strategy_run_id = %s
            """,
            (strategy_run_id,),
        ).fetchone()
        if head is None:
            return None, [], [], []
        rows = conn.execute(
            """
            SELECT signal_id, listing_id::text, signal_date, signal_type, score, reason
            FROM strategy_lab.signal_dataset
            WHERE strategy_run_id = %s
            ORDER BY ordinal
            """,
            (strategy_run_id,),
        ).fetchall()
        day_rows: list[tuple] = []
        selection_rows: list[tuple] = []
        if head[0] == v2_schema_version:
            day_rows = conn.execute(
                """
                SELECT signal_date
                FROM strategy_lab.signal_selection_day
                WHERE strategy_run_id = %s
                ORDER BY signal_date
                """,
                (strategy_run_id,),
            ).fetchall()
            selection_rows = conn.execute(
                """
                SELECT signal_date, listing_id::text, rank, score
                FROM strategy_lab.signal_selection
                WHERE strategy_run_id = %s
                ORDER BY signal_date, rank
                """,
                (strategy_run_id,),
            ).fetchall()
    return head, rows, day_rows, selection_rows


__all__ = [
    "read_signal_dataset_bundle",
    "read_strategy_run_event_header_row",
    "read_strategy_run_params_row",
    "read_strategy_run_ref_row",
    "read_universe_dataset_header_row",
    "read_universe_membership_rows",
]
