"""Low-level PostgreSQL persistence and reads for strategy_lab StrategyRuns."""

from __future__ import annotations

import sys
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


class StrategyRunConflictError(RuntimeError):
    """An existing strategy_run_id was re-published. Published runs are immutable."""


def _emit_publish_stage(stage: str, **metrics: int | float) -> None:
    """Emit bounded stage evidence without IDs, SQL, parameters or row values."""
    payload = {"stage": stage, **metrics}
    import json

    print(
        "PRO_STRATEGY_PERSIST_STAGE="
        + json.dumps(payload, sort_keys=True, separators=(",", ":")),
        file=sys.stderr,
        flush=True,
    )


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
        persistence_started = time.perf_counter()
        _emit_publish_stage("transaction_open_begin")
        with psycopg.connect(db_url) as conn, conn.cursor() as cursor:
            _emit_publish_stage("transaction_open_complete")
            phase_started = time.perf_counter()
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
            _emit_publish_stage(
                "duplicate_check_complete",
                elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
            )
            phase_started = time.perf_counter()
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
            _emit_publish_stage(
                "strategy_run_header_insert_complete",
                elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
            )
            # Psycopg 3 executemany pipelines parameter sets through one cursor.
            # Keep all three batches in the same transaction so published StrategyRun
            # and its immutable datasets remain all-or-nothing.
            if selection_days:
                phase_started = time.perf_counter()
                _emit_publish_stage(
                    "selection_day_insert_begin",
                    row_count=len(selection_days),
                )
                cursor.executemany(
                    """
                    INSERT INTO strategy_lab.signal_selection_day (
                        strategy_run_id, signal_date, selection_count
                    ) VALUES (%s, %s, %s)
                    """,
                    selection_days,
                )
                _emit_publish_stage(
                    "selection_day_insert_complete",
                    row_count=len(selection_days),
                    elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
                )
            if selections:
                phase_started = time.perf_counter()
                _emit_publish_stage(
                    "selection_insert_begin",
                    row_count=len(selections),
                )
                cursor.executemany(
                    """
                    INSERT INTO strategy_lab.signal_selection (
                        strategy_run_id, signal_date, listing_id, rank, score
                    ) VALUES (%s, %s, %s, %s, %s)
                    """,
                    selections,
                )
                _emit_publish_stage(
                    "selection_insert_complete",
                    row_count=len(selections),
                    elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
                )
            if signals:
                phase_started = time.perf_counter()
                _emit_publish_stage(
                    "signal_dataset_insert_begin",
                    row_count=len(signals),
                )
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
                _emit_publish_stage(
                    "signal_dataset_insert_complete",
                    row_count=len(signals),
                    elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
                )
            _emit_publish_stage("commit_begin")
            phase_started = time.perf_counter()
            conn.commit()
            _emit_publish_stage(
                "commit_complete",
                commit_elapsed_ms=round((time.perf_counter() - phase_started) * 1000, 3),
                transaction_elapsed_ms=round(
                    (time.perf_counter() - persistence_started) * 1000, 3
                ),
            )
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
