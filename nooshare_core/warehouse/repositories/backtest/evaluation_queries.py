"""Atomic PostgreSQL publication of Signal Evaluation runs."""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.types.json import Jsonb


class EvaluationRecordConflictError(RuntimeError):
    """An existing evaluation_run_id was published with different content."""

    def __init__(self, evaluation_run_id: str, stored_hash: str, new_hash: str) -> None:
        self.evaluation_run_id = evaluation_run_id
        self.stored_hash = stored_hash
        self.new_hash = new_hash
        super().__init__(
            f"evaluation_run_id {evaluation_run_id!r} is already published "
            f"with different content (stored={stored_hash[:12]} "
            f"new={new_hash[:12]}); a finished evaluation is immutable — use a new id"
        )


def publish_signal_evaluation_bundle(
    db_url: str,
    *,
    evaluation_run_id: str,
    digest: str,
    run_row: tuple[Any, ...],
    forward_rows: list[tuple[Any, ...]],
    summary_rows: list[tuple[Any, ...]],
) -> str:
    """Insert one evaluation run with observations and summaries."""
    with psycopg.connect(db_url) as conn:
        cur = conn.cursor()
        existing = cur.execute(
            "SELECT result_content_hash FROM backtest.signal_evaluation_run "
            "WHERE evaluation_run_id = %s",
            (evaluation_run_id,),
        ).fetchone()
        if existing is not None:
            cur.close()
            if existing[0] == digest:
                return "duplicate"
            raise EvaluationRecordConflictError(
                evaluation_run_id, str(existing[0]), digest
            )

        (
            run_id,
            strategy_run_id,
            strategy_schema_version,
            strategy_content_hash,
            price_convention,
            reference_basis,
            horizons,
            universe_tag,
            universe_size,
            start_date,
            end_date,
            observation_start_date,
            observation_end_date,
            signal_count,
            row_count,
            replayability,
            input_fingerprint,
            event_evaluation,
            result_content_hash,
        ) = run_row
        cur.execute(
            """
            INSERT INTO backtest.signal_evaluation_run (
                evaluation_run_id, strategy_run_id, strategy_run_schema_version,
                strategy_run_content_hash, price_convention, reference_basis,
                horizons, universe_tag, universe_size, start_date, end_date,
                observation_start_date, observation_end_date,
                signal_count, row_count, replayability, input_fingerprint,
                event_evaluation, result_content_hash
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                strategy_run_id,
                strategy_schema_version,
                strategy_content_hash,
                price_convention,
                reference_basis,
                Jsonb(list(horizons)),
                universe_tag,
                universe_size,
                start_date,
                end_date,
                observation_start_date,
                observation_end_date,
                signal_count,
                row_count,
                replayability,
                Jsonb(input_fingerprint) if input_fingerprint is not None else None,
                Jsonb(event_evaluation) if event_evaluation is not None else None,
                result_content_hash,
            ),
        )
        cur.executemany(
            """
            INSERT INTO backtest.signal_forward_return (
                evaluation_run_id, signal_id, horizon_days, listing_id, signal_date,
                signal_type, status, reference_date, reference_price,
                observation_date, observation_price, forward_return
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            forward_rows,
        )
        cur.executemany(
            """
            INSERT INTO backtest.signal_evaluation_summary (
                evaluation_run_id, horizon_days, sample_count, excluded_count,
                mean_return, median_return, win_rate, min_return, max_return,
                exclusions
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    evaluation_run_id,
                    horizon_days,
                    sample_count,
                    excluded_count,
                    mean_return,
                    median_return,
                    win_rate,
                    min_return,
                    max_return,
                    Jsonb(exclusions),
                )
                for (
                    horizon_days,
                    sample_count,
                    excluded_count,
                    mean_return,
                    median_return,
                    win_rate,
                    min_return,
                    max_return,
                    exclusions,
                ) in summary_rows
            ],
        )
        cur.close()
        conn.commit()
    return "published"


__all__ = ["EvaluationRecordConflictError", "publish_signal_evaluation_bundle"]
