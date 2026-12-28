"""Provider Catalog — read-only API over the NEW Strategy domain products."""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from nooshare_core.warehouse.repositories.strategy import provider_queries as queries

log = logging.getLogger(__name__)

router = APIRouter(prefix="/provider", tags=["provider-catalog"])

MAX_LIMIT = 1000
RUN_COLUMNS = queries.RUN_COLUMNS
SIGNAL_COLUMNS = queries.SIGNAL_COLUMNS


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _project(row: dict[str, Any], columns: tuple[str, ...]) -> dict[str, Any]:
    return {name: _jsonable(row.get(name)) for name in columns}


@router.get("/health")
def provider_health() -> dict[str, Any]:
    """Liveness plus whether the new Provider tables are actually reachable."""
    try:
        return {
            "state": "ok",
            "strategy_runs": queries.provider_health_count(),
        }
    except Exception as exc:  # noqa: BLE001 - surfaced as an explicit state
        log.warning("provider health probe failed: %s", exc)
        return {"state": "unavailable", "reason": str(exc)}


@router.get("/strategy-runs")
def list_strategy_runs(
    limit: int = Query(default=100, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    experiment_id: str | None = None,
    variant_id: str | None = None,
    plugin_id: str | None = None,
    identity_verification: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Paginated StrategyRun list, newest first, with honest filters."""
    rows = queries.list_strategy_runs(
        limit=limit,
        offset=offset,
        experiment_id=experiment_id,
        variant_id=variant_id,
        plugin_id=plugin_id,
        identity_verification=identity_verification,
        status=status,
    )
    return {
        "items": [_project(row, RUN_COLUMNS) for row in rows],
        "limit": limit,
        "offset": offset,
        "returned": len(rows),
    }


@router.get("/strategy-runs/{strategy_run_id}")
def get_strategy_run(strategy_run_id: str) -> dict[str, Any]:
    """One StrategyRun: identity, parameters, universe, fingerprints, dataset."""
    rows = queries.get_strategy_run(strategy_run_id)
    if not rows:
        raise HTTPException(status_code=404, detail=f"strategy_run {strategy_run_id} not found")
    return _project(rows[0], RUN_COLUMNS)


@router.get("/strategy-runs/{strategy_run_id}/signals")
def list_strategy_run_signals(
    strategy_run_id: str,
    limit: int = Query(default=500, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    listing_id: str | None = None,
    signal_type: str | None = None,
) -> dict[str, Any]:
    """The published Signal Dataset rows, in their stored deterministic order."""
    head = queries.get_signal_dataset_head(strategy_run_id)
    if not head:
        raise HTTPException(status_code=404, detail=f"strategy_run {strategy_run_id} not found")
    rows = queries.list_signal_dataset_rows(
        strategy_run_id,
        limit=limit,
        offset=offset,
        listing_id=listing_id,
        signal_type=signal_type,
    )
    return {
        "dataset": {
            "schema_version": head[0]["signal_dataset_schema_version"],
            "content_hash": head[0]["signal_dataset_content_hash"],
            "row_count": head[0]["signal_dataset_row_count"],
            "ordering": head[0]["signal_dataset_ordering"],
        },
        "items": [_project(row, SIGNAL_COLUMNS) for row in rows],
        "limit": limit,
        "offset": offset,
        "returned": len(rows),
    }


@router.get("/strategy-runs/{strategy_run_id}/selections")
def list_strategy_run_selections(
    strategy_run_id: str,
    limit: int = Query(default=500, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """The p0.v2 daily target snapshot, including explicit empty decision days."""
    head = queries.get_selection_dataset_head(strategy_run_id)
    if not head:
        raise HTTPException(status_code=404, detail=f"strategy_run {strategy_run_id} not found")
    dataset = head[0]
    decision_day_count = queries.count_selection_days(strategy_run_id)
    selection_row_count = queries.count_selection_rows(strategy_run_id)
    day_rows = queries.list_selection_days(strategy_run_id, limit=limit, offset=offset)
    dates = [row["signal_date"] for row in day_rows]
    selection_rows = queries.list_selection_rows(strategy_run_id, dates)
    by_day: dict[date, list[dict[str, Any]]] = {
        row["signal_date"]: [] for row in day_rows
    }
    for row in selection_rows:
        by_day[row["signal_date"]].append(
            {
                "listing_id": _jsonable(row["listing_id"]),
                "rank": row["rank"],
                "score": _jsonable(row["score"]),
            }
        )
    items = [
        {
            "signal_date": _jsonable(row["signal_date"]),
            "selection_count": row["selection_count"],
            "selections": by_day[row["signal_date"]],
        }
        for row in day_rows
    ]
    return {
        "dataset": {
            "schema_version": dataset["signal_dataset_schema_version"],
            "content_hash": dataset["signal_dataset_content_hash"],
            "signal_row_count": dataset["signal_dataset_row_count"],
            "snapshot_available": dataset["signal_dataset_schema_version"] == "p0.v2",
            "decision_day_count": decision_day_count,
            "selection_row_count": selection_row_count,
        },
        "items": items,
        "limit": limit,
        "offset": offset,
        "returned": len(items),
    }


@router.get("/experiments")
def list_experiments(
    limit: int = Query(default=100, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Paginated formal Experiment definitions; no StrategyRun is required."""
    rows = queries.list_experiment_definitions(limit=limit, offset=offset)
    total = queries.count_experiment_definitions()
    return {
        "items": rows,
        "limit": limit,
        "offset": offset,
        "returned": len(rows),
        "total": total,
    }


@router.get("/experiments/{experiment_id}")
def get_experiment(experiment_id: str) -> dict[str, Any]:
    """One formal Experiment and its immutable Variant definitions."""
    definitions = queries.get_experiment_definitions(experiment_id)
    if not definitions:
        raise HTTPException(
            status_code=404, detail=f"experiment {experiment_id} not found"
        )
    variants = queries.list_experiment_variants(experiment_id)
    return {"experiment": definitions[0], "variants": variants}


__all__ = ["router"]
