"""Persist Signal Evaluation results into backtest.* (research-only mode).

Write-once, like every other published Backtest fact: an evaluation run that
already exists with identical content is reported as a duplicate, one that exists
with different content is rejected, and the database independently refuses any
mutation (warehouse revision 0011).

Signal Evaluation writes no account facts. There is no cash, position, order,
fill or equity row here, and the run identity is ``evaluation_run_id`` — never a
``backtest_run_id``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.signal_evaluation import SignalEvaluationResult
from nooshare_core.warehouse.repositories.backtest.evaluation_queries import (
    EvaluationRecordConflictError,
    publish_signal_evaluation_bundle,
)


class EvaluationConflictError(Exception):
    """An existing evaluation_run_id was re-published with different content."""


@dataclass(frozen=True)
class EvaluationPublication:
    evaluation_run_id: str
    outcome: str  # published | duplicate
    result_content_hash: str
    row_count: int
    summary_count: int


def evaluation_content_hash(result: SignalEvaluationResult) -> str:
    """Deterministic digest of an evaluation's published content."""
    canonical = json.dumps(result.to_dict(), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def publish_signal_evaluation(
    db_url: str, result: SignalEvaluationResult
) -> EvaluationPublication:
    """Publish one evaluation run with all of its observations and summaries."""
    digest = evaluation_content_hash(result)
    run_row = (
        result.evaluation_run_id,
        result.strategy_run_ref.strategy_run_id,
        result.strategy_run_ref.schema_version,
        result.strategy_run_ref.content_hash,
        result.config.price_convention,
        result.config.reference_basis,
        tuple(result.config.horizons),
        result.universe_tag,
        result.universe_size,
        result.start_date,
        result.end_date,
        result.observation_start_date,
        result.observation_end_date,
        result.signal_count,
        result.row_count,
        result.replayability,
        result.input_fingerprint.to_dict() if result.input_fingerprint else None,
        result.event_evaluation,
        digest,
    )
    forward_rows = [
        (
            result.evaluation_run_id,
            row.signal_id,
            row.horizon_days,
            uuid.UUID(row.listing_id),
            row.signal_date,
            row.signal_type,
            row.status,
            row.reference_date,
            None if row.reference_price is None else Decimal(row.reference_price),
            row.observation_date,
            None if row.observation_price is None else Decimal(row.observation_price),
            None if row.forward_return is None else Decimal(row.forward_return),
        )
        for row in result.rows
    ]
    summary_rows = [
        (
            summary.horizon_days,
            summary.sample_count,
            summary.excluded_count,
            None if summary.mean_return is None else Decimal(summary.mean_return),
            None if summary.median_return is None else Decimal(summary.median_return),
            None if summary.win_rate is None else Decimal(summary.win_rate),
            None if summary.min_return is None else Decimal(summary.min_return),
            None if summary.max_return is None else Decimal(summary.max_return),
            summary.exclusions,
        )
        for summary in result.summaries
    ]
    try:
        outcome = publish_signal_evaluation_bundle(
            db_url,
            evaluation_run_id=result.evaluation_run_id,
            digest=digest,
            run_row=run_row,
            forward_rows=forward_rows,
            summary_rows=summary_rows,
        )
    except EvaluationRecordConflictError as exc:
        raise EvaluationConflictError(str(exc)) from exc
    if outcome == "duplicate":
        return EvaluationPublication(result.evaluation_run_id, "duplicate", digest, 0, 0)
    return EvaluationPublication(
        result.evaluation_run_id,
        "published",
        digest,
        len(result.rows),
        len(result.summaries),
    )


__all__ = [
    "EvaluationConflictError",
    "EvaluationPublication",
    "evaluation_content_hash",
    "publish_signal_evaluation",
]
