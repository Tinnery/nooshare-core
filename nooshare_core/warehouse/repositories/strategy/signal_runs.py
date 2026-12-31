"""Low-level PostgreSQL persistence and reads for strategy_lab StrategyRuns."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


class StrategyRunConflictError(RuntimeError):
    """An existing strategy_run_id was re-published. Published runs are immutable."""


def read_strategy_run_meta(
    db_url: str, strategy_run_id: str
) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        return conn.execute(
            "SELECT plugin_id, params, signal_dataset_content_hash "
            "FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (strategy_run_id,),
        ).fetchone()


def publish_strategy_run_rows(
    db_url: str,
    *,
    run: dict[str, Any],
    selection_days: list[tuple[str, Any, int]],
    selections: list[tuple[str, Any, uuid.UUID, int, Any]],
    signals: list[tuple[str, str, uuid.UUID, Any, str, Any, Any, str, int]],
) -> None:
    try:
        with psycopg.connect(db_url) as conn, conn.cursor() as cursor:
            existing = cursor.execute(
                "SELECT strategy_run_id FROM strategy_lab.strategy_run "
                "WHERE strategy_run_id = %s",
                (run["strategy_run_id"],),
            ).fetchone()
            if existing is not None:
                raise StrategyRunConflictError(
                    f"strategy_run_id {run['strategy_run_id']!r} already exists; "
                    "published StrategyRuns are immutable — use a new run id"
                )
            started = run["started_at"] or datetime.now(UTC)
            cursor.execute(
                """
                INSERT INTO strategy_lab.strategy_run (
                    strategy_run_id, experiment_id, variant_id,
                    plugin_id, plugin_version, strategy_repo_commit_hash,
                    plugin_artifact_sha256, contract_version, identity_verification,
                    params, param_schema_version, universe, universe_dataset_id,
                    decision_cadence, resolution,
                    price_convention, backtest_runtime_version, input_fingerprints,
                    signal_dataset_schema_version, signal_dataset_content_hash,
                    signal_dataset_row_count, signal_dataset_ordering,
                    status, result_summary, started_at, finished_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    run["strategy_run_id"],
                    run["experiment_id"],
                    run["variant_id"],
                    run["plugin_id"],
                    run["plugin_version"],
                    run["strategy_repo_commit_hash"],
                    run["plugin_artifact_sha256"],
                    run["contract_version"],
                    run["identity_verification"],
                    Jsonb(run["params"]),
                    run["param_schema_version"],
                    Jsonb(run["universe_payload"]),
                    (
                        None
                        if run["universe_dataset_id"] is None
                        else uuid.UUID(run["universe_dataset_id"])
                    ),
                    run["decision_cadence"],
                    run["resolution"],
                    run["price_convention"],
                    run["backtest_runtime_version"],
                    Jsonb(list(run["input_fingerprints"])),
                    run["dataset_schema_version"],
                    run["dataset_content_hash"],
                    run["dataset_row_count"],
                    run["dataset_ordering"],
                    "COMPLETED",
                    Jsonb(run["summary"]),
                    started,
                    datetime.now(UTC),
                ),
            )
            # Psycopg 3 executemany pipelines parameter sets through one cursor.
            # Keep all three batches in the same transaction so published StrategyRun
            # and its immutable datasets remain all-or-nothing.
            if selection_days:
                cursor.executemany(
                    """
                    INSERT INTO strategy_lab.signal_selection_day (
                        strategy_run_id, signal_date, selection_count
                    ) VALUES (%s, %s, %s)
                    """,
                    selection_days,
                )
            if selections:
                cursor.executemany(
                    """
                    INSERT INTO strategy_lab.signal_selection (
                        strategy_run_id, signal_date, listing_id, rank, score
                    ) VALUES (%s, %s, %s, %s, %s)
                    """,
                    selections,
                )
            if signals:
                cursor.executemany(
                    """
                    INSERT INTO strategy_lab.signal_dataset (
                        strategy_run_id, signal_id, listing_id, signal_date, signal_type,
                        score, reason, schema_version, ordinal
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (strategy_run_id, signal_id) DO NOTHING
                    """,
                    signals,
                )
            conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        raise StrategyRunConflictError(
            f"strategy_run_id {run['strategy_run_id']!r} already exists; "
            "published StrategyRuns are immutable — use a new run id"
        ) from exc


__all__ = [
    "StrategyRunConflictError",
    "publish_strategy_run_rows",
    "read_strategy_run_meta",
]
