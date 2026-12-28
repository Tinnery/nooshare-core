"""PostgreSQL queries for the legacy Strategy catalog API and CLI."""

from __future__ import annotations

from typing import Any

from psycopg2.extras import RealDictCursor

from nooshare_core.warehouse.database.legacy_strategy import get_connection


def _fetch(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def _fetch_one(sql: str, params: tuple = ()) -> dict[str, Any] | None:
    rows = _fetch(sql, params)
    return rows[0] if rows else None


def _execute(sql: str, params: tuple = ()) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()


def health_count() -> int:
    row = _fetch_one("SELECT count(*) AS n_runs FROM strategy_lab.experiment_run")
    return int(row["n_runs"]) if row else 0


def list_experiments() -> list[dict[str, Any]]:
    return _fetch(
        "SELECT e.experiment_id, e.experiment_key, e.name, e.description, "
        "       e.created_at, count(r.run_id) AS n_runs "
        "FROM strategy_lab.experiment e "
        "LEFT JOIN strategy_lab.experiment_run r ON r.experiment_id = e.experiment_id "
        "GROUP BY e.experiment_id ORDER BY e.created_at DESC"
    )


def list_runs(
    *,
    experiment_id: str | None,
    status: str | None,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT r.run_id, r.experiment_id, r.variant_key, r.status, "
        "       r.started_at, r.finished_at, r.strategy_commit, r.variant_id, "
        "       s.total_return, s.annual_return, s.sharpe, s.max_drawdown, "
        "       s.win_rate, s.n_signals, s.n_orders, s.n_fills, s.n_trades, "
        "       s.avg_holding_days, "
        "       (p.run_id IS NOT NULL) AS has_package "
        "FROM strategy_lab.experiment_run r "
        "LEFT JOIN strategy_lab.run_summary s ON s.run_id = r.run_id "
        "LEFT JOIN strategy_lab.run_package p ON p.run_id = r.run_id "
        "WHERE (%s::uuid IS NULL OR r.experiment_id = %s::uuid) "
        "  AND (%s::text IS NULL OR r.status = %s) "
        "ORDER BY r.started_at DESC NULLS LAST "
        "LIMIT %s OFFSET %s",
        (experiment_id, experiment_id, status, status, limit, offset),
    )


def get_run(run_id: str) -> dict[str, Any] | None:
    return _fetch_one(
        "SELECT run_id, experiment_id, variant_key, variant_id, config, status, "
        "       started_at, finished_at, error_message, strategy_commit, "
        "       input_manifest, execution_policy "
        "FROM strategy_lab.experiment_run WHERE run_id = %s::uuid",
        (run_id,),
    )


def get_run_summary(run_id: str) -> dict[str, Any] | None:
    return _fetch_one(
        "SELECT * FROM strategy_lab.run_summary WHERE run_id = %s::uuid", (run_id,)
    )


def has_run_package(run_id: str) -> bool:
    return _fetch_one(
        "SELECT 1 AS yes FROM strategy_lab.run_package WHERE run_id = %s::uuid",
        (run_id,),
    ) is not None


def get_run_package(run_id: str) -> dict[str, Any] | None:
    return _fetch_one(
        "SELECT run_id, schema_version, package, created_at "
        "FROM strategy_lab.run_package WHERE run_id = %s::uuid",
        (run_id,),
    )


def list_run_signals(run_id: str, limit: int) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT signal_id, exchange, canonical_id, signal_date, signal_type, "
        "       decision_status, feature_values, rule_values, reason_codes, target_weight "
        "FROM strategy_lab.run_signal WHERE run_id = %s::uuid "
        "ORDER BY signal_date, exchange, canonical_id LIMIT %s",
        (run_id, limit),
    )


def list_run_orders(run_id: str, limit: int) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT order_id, signal_id, exchange, canonical_id, decision_date, "
        "       order_date, side, requested_qty, filled_qty, status, reject_reason, "
        "       exit_event_id, decision_reason "
        "FROM strategy_lab.run_order WHERE run_id = %s::uuid "
        "ORDER BY order_date, order_id LIMIT %s",
        (run_id, limit),
    )


def list_run_fills(run_id: str, limit: int) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT f.fill_id, f.order_id, f.fill_date, f.filled_qty, f.fill_price, "
        "       f.commission, f.stamp_duty, f.transfer_fee, f.slippage_cost, "
        "       o.exchange, o.canonical_id, o.side "
        "FROM strategy_lab.run_fill f "
        "JOIN strategy_lab.run_order o ON o.order_id = f.order_id AND o.run_id = f.run_id "
        "WHERE f.run_id = %s::uuid "
        "ORDER BY f.fill_date, f.fill_id LIMIT %s",
        (run_id, limit),
    )


def list_run_trades(run_id: str, limit: int) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT trade_id, exchange, canonical_id, initial_signal_id, opened_date, "
        "       closed_date, status, entry_qty, exit_qty, avg_entry_price, "
        "       avg_exit_price, gross_pnl, net_pnl, gross_return, net_return, "
        "       total_cost, holding_days, exit_reason "
        "FROM strategy_lab.run_trade WHERE run_id = %s::uuid "
        "ORDER BY opened_date, trade_id LIMIT %s",
        (run_id, limit),
    )


def list_run_equity(run_id: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT date, cash, market_value, total_asset, nav, cumulative_return "
        "FROM strategy_lab.run_equity_point WHERE run_id = %s::uuid ORDER BY date",
        (run_id,),
    )


def list_run_trade_fill_allocations(run_id: str, limit: int) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT trade_id, fill_id, allocation_role, allocated_qty "
        "FROM strategy_lab.run_trade_fill WHERE run_id = %s::uuid "
        "ORDER BY trade_id, fill_id, allocation_role LIMIT %s",
        (run_id, limit),
    )


def list_run_exit_events(run_id: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT exit_event_id, trade_id, decision_date, reason, "
        "       reference_price, stop_price, take_price, status, created_at "
        "FROM strategy_lab.run_exit_event WHERE run_id = %s::uuid "
        "ORDER BY decision_date, exit_event_id",
        (run_id,),
    )


def find_listing(canonical_id: str, exchange: str) -> dict[str, Any] | None:
    return _fetch_one(
        "SELECT listing_id, exchange_code || symbol_code AS symbol "
        "FROM market.listing "
        "WHERE symbol_code = %s AND exchange_code = %s",
        (canonical_id, exchange),
    )


def list_hfq_bars(listing_id: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT db.trade_date AS date, "
        "       db.open_price * af.adjustment_factor AS open, "
        "       db.high_price * af.adjustment_factor AS high, "
        "       db.low_price * af.adjustment_factor AS low, "
        "       db.close_price * af.adjustment_factor AS close, "
        "       db.volume_quantity AS volume "
        "FROM market.daily_bar db "
        "JOIN market.daily_adjustment_factor af "
        "    ON db.listing_id = af.listing_id "
        "    AND db.trade_date = af.trade_date "
        "    AND af.adjustment_method = 'HFQ' "
        "WHERE db.listing_id = %s::uuid "
        "  AND db.trade_date >= %s AND db.trade_date <= %s "
        "ORDER BY db.trade_date",
        (listing_id, start_date, end_date),
    )


def list_raw_bars(listing_id: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT db.trade_date AS date, "
        "       db.open_price AS open, db.high_price AS high, "
        "       db.low_price AS low, db.close_price AS close, "
        "       db.volume_quantity AS volume "
        "FROM market.daily_bar db "
        "WHERE db.listing_id = %s::uuid "
        "  AND db.trade_date >= %s AND db.trade_date <= %s "
        "ORDER BY db.trade_date",
        (listing_id, start_date, end_date),
    )


def insert_legacy_experiment(
    experiment_id: str, experiment_key: str, name: str, description: str
) -> None:
    _execute(
        "INSERT INTO strategy_lab.experiment "
        "(experiment_id, experiment_key, name, description) "
        "VALUES (%s, %s, %s, %s)",
        (experiment_id, experiment_key, name, description),
    )


def list_experiments_for_cli() -> list[dict[str, Any]]:
    return _fetch(
        "SELECT e.experiment_id, e.experiment_key, e.name, e.description, "
        "       e.created_at, COUNT(r.run_id) as run_count "
        "FROM strategy_lab.experiment e "
        "LEFT JOIN strategy_lab.experiment_run r ON e.experiment_id = r.experiment_id "
        "GROUP BY e.experiment_id, e.experiment_key, e.name, e.description, e.created_at "
        "ORDER BY e.created_at DESC"
    )


def list_runs_for_cli(experiment_id: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT run_id, variant_key, status, created_at, started_at, finished_at "
        "FROM strategy_lab.experiment_run "
        "WHERE experiment_id = %s "
        "ORDER BY created_at DESC",
        (experiment_id,),
    )


__all__ = [
    "find_listing",
    "get_run",
    "get_run_package",
    "get_run_summary",
    "has_run_package",
    "health_count",
    "insert_legacy_experiment",
    "list_experiments",
    "list_experiments_for_cli",
    "list_hfq_bars",
    "list_raw_bars",
    "list_run_equity",
    "list_run_exit_events",
    "list_run_fills",
    "list_run_orders",
    "list_run_signals",
    "list_run_trade_fill_allocations",
    "list_run_trades",
    "list_runs",
    "list_runs_for_cli",
]
