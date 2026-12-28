"""RunPackage Catalog 只读 API（strategy 的领域接口）。

只读约束：不提供任何写端点；数据全部来自 strategy_lab 产物表
（run_package / run_summary / experiment_run 等，v0.2_compat 结构）。
SQL 由 Warehouse repository 提供，Strategy 只负责领域接口与 DTO 投影。
"""
from __future__ import annotations

import logging
import uuid as uuid_mod

from fastapi import FastAPI, HTTPException, Query

from nooshare_core.warehouse.repositories.strategy import legacy_catalog as queries

from .dto import (
    signal_from_row,
    order_from_row,
    fill_from_row,
    trade_from_row,
    allocation_from_row,
    equity_from_row,
    exit_event_from_row,
)

log = logging.getLogger(__name__)

app = FastAPI(title="NooShare Strategy Catalog API", version="0.3.0")

from .provider_api import router as provider_router  # noqa: E402

app.include_router(provider_router)


def _uuid_or_404(run_id: str) -> str:
    try:
        return str(uuid_mod.UUID(run_id))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail=f"run {run_id} not found")


def _get_configured_factor_set_id() -> str:
    from nooshare_core.strategy.config import MARKET_FACTOR_SET_ID

    return MARKET_FACTOR_SET_ID


def _assert_factor_set_published(factor_set_id: str) -> None:
    log.debug(
        "WP-12: market.daily_adjustment_factor 无 factor_set_id 维度，"
        "跳过版本状态校验（factor_set_id=%s 仅用于 provenance 追溯）",
        factor_set_id,
    )


def _require_run(run_id: str) -> dict:
    run_id = _uuid_or_404(run_id)
    run = queries.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"run {run_id} not found")
    return run


@app.get("/catalog/health")
def health() -> dict:
    return {"status": "ok", "n_runs": queries.health_count()}


@app.get("/catalog/experiments")
def list_experiments() -> list[dict]:
    return queries.list_experiments()


@app.get("/catalog/runs")
def list_runs(
    experiment_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[dict]:
    if experiment_id is not None:
        try:
            experiment_id = str(uuid_mod.UUID(experiment_id))
        except (ValueError, AttributeError, TypeError):
            return []
    return queries.list_runs(
        experiment_id=experiment_id,
        status=status,
        limit=limit,
        offset=offset,
    )


@app.get("/catalog/runs/{run_id}")
def get_run(run_id: str) -> dict:
    run = _require_run(run_id)
    run["summary"] = queries.get_run_summary(run_id)
    run["has_package"] = queries.has_run_package(run_id)
    return run


@app.get("/catalog/runs/{run_id}/package")
def get_run_package(run_id: str) -> dict:
    run_id = _uuid_or_404(run_id)
    row = queries.get_run_package(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"run package for {run_id} not found")
    return row["package"]


@app.get("/catalog/runs/{run_id}/signals")
def get_run_signals(run_id: str, limit: int = Query(default=500, le=5000)) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_signals(run_id, limit)
    return [signal_from_row(r) for r in rows]


@app.get("/catalog/runs/{run_id}/orders")
def get_run_orders(run_id: str, limit: int = Query(default=2000, le=10000)) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_orders(run_id, limit)
    return [order_from_row(r) for r in rows]


@app.get("/catalog/runs/{run_id}/fills")
def get_run_fills(run_id: str, limit: int = Query(default=5000, le=20000)) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_fills(run_id, limit)
    return [fill_from_row(r, r) for r in rows]


@app.get("/catalog/runs/{run_id}/trades")
def get_run_trades(run_id: str, limit: int = Query(default=2000, le=10000)) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_trades(run_id, limit)
    return [trade_from_row(r) for r in rows]


@app.get("/catalog/runs/{run_id}/equity")
def get_run_equity(run_id: str) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_equity(run_id)
    return [equity_from_row(r) for r in rows]


@app.get("/catalog/runs/{run_id}/trade-fill-allocations")
def get_run_trade_fill_allocations(
    run_id: str, limit: int = Query(default=5000, le=20000)
) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_trade_fill_allocations(run_id, limit)
    return [allocation_from_row(r) for r in rows]


@app.get("/catalog/runs/{run_id}/exit-events")
def get_run_exit_events(run_id: str) -> list[dict]:
    _require_run(run_id)
    rows = queries.list_run_exit_events(run_id)
    return [exit_event_from_row(r) for r in rows]


@app.get("/bars")
def get_bars(
    canonical_id: str = Query(...),
    exchange: str = Query(...),
    start_date: str = Query(...),
    end_date: str = Query(...),
    price_basis: str = Query(default="hfq"),
) -> dict:
    listing = queries.find_listing(canonical_id, exchange)
    if listing is None:
        raise HTTPException(
            status_code=404,
            detail=f"canonical_id={canonical_id} exchange={exchange} not found in market.listing",
        )
    symbol = listing["symbol"]
    listing_id = listing["listing_id"]

    if price_basis == "hfq":
        fsid = _get_configured_factor_set_id()
        _assert_factor_set_published(fsid)
        rows = queries.list_hfq_bars(listing_id, start_date, end_date)
    else:
        rows = queries.list_raw_bars(listing_id, start_date, end_date)

    bars = [
        {
            "date": str(r["date"]),
            "open": r["open"],
            "high": r["high"],
            "low": r["low"],
            "close": r["close"],
            "volume": r.get("volume"),
        }
        for r in rows
    ]
    return {
        "bars": bars,
        "symbol": symbol,
        "price_basis": price_basis,
        **({"factor_set_id": _get_configured_factor_set_id()} if price_basis == "hfq" else {}),
    }
