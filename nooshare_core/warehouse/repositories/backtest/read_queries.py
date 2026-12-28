"""Read-only PostgreSQL queries behind the Backtest Read API."""

from __future__ import annotations

from typing import Any

import psycopg

RUN_SUMMARY_COLUMNS = (
    "backtest_run_id",
    "strategy_run_id",
    "listing_id",
    "universe_fingerprint",
    "universe_size",
    "start_date",
    "end_date",
    "initial_cash",
    "final_cash",
    "final_equity",
    "total_return",
    "replayability",
    "created_at",
)

RUN_DETAIL_COLUMNS = RUN_SUMMARY_COLUMNS + (
    "strategy_run_schema_version",
    "strategy_run_content_hash",
    "plugin_artifact_hash",
    "strategy_repo_commit",
    "market_data_fingerprint",
    "signal_dataset_fingerprint",
)

ORDER_COLUMNS = (
    "order_id", "listing_id", "side", "status", "reason", "requested_shares",
    "filled_shares", "target_weight", "decision_date", "execution_date",
    "signal_id", "trade_id", "exit_event_id", "trigger_type", "trigger_price",
    "intraday_timestamp",
)
FILL_COLUMNS = (
    "fill_id", "order_id", "listing_id", "side", "shares", "price", "commission",
    "stamp_duty", "transfer_fee", "slippage", "net_cash", "trade_date", "fill_seq",
    "trade_id", "exit_event_id", "intraday_timestamp",
)
TRADE_COLUMNS = (
    "trade_id", "listing_id", "initial_signal_id", "opened_date", "closed_date",
    "status", "entry_qty", "exit_qty", "open_qty", "avg_entry_price",
    "avg_exit_price", "gross_pnl", "net_pnl", "gross_return", "net_return",
    "total_cost", "holding_days", "exit_reason",
)
EXIT_EVENT_COLUMNS = (
    "exit_event_id", "trade_id", "listing_id", "decision_date", "reason",
    "reference_price", "stop_price", "take_price", "status", "trigger_type",
    "triggered_at",
)
CASH_COLUMNS = (
    "seq", "trade_date", "kind", "listing_id", "shares", "cash_delta",
    "balance_after", "note", "intraday_timestamp",
)
POSITION_COLUMNS = (
    "trade_date", "listing_id", "shares", "avg_cost", "last_price",
    "market_value", "price_stale",
)
EQUITY_COLUMNS = (
    "trade_date", "point_seq", "cash", "market_value", "total_asset", "nav",
    "cumulative_return",
)
DEVIATION_COLUMNS = (
    "seq", "trade_date", "listing_id", "target_weight", "target_shares",
    "filled_shares", "reason",
)
VALIDATION_COLUMNS = (
    "check_id", "status", "expected", "actual", "message", "validated_at",
)
ALLOCATION_COLUMNS = ("trade_id", "fill_id", "allocation_role", "allocated_qty")

FACT_QUERIES: dict[str, tuple[str, tuple[str, ...], tuple[str, ...], str]] = {
    "orders": ("order_event", ORDER_COLUMNS, ("listing_id", "status"), "execution_date, order_id"),
    "fills": ("fill_event", FILL_COLUMNS, ("listing_id", "side"), "trade_date, fill_seq, fill_id"),
    "trades": ("trade_lifecycle", TRADE_COLUMNS, ("listing_id", "status"), "opened_date, trade_id"),
    "exit_events": ("exit_event", EXIT_EVENT_COLUMNS, ("status",), "decision_date, exit_event_id"),
    "cash_ledger": ("cash_ledger", CASH_COLUMNS, ("kind",), "seq"),
    "positions": ("position_snapshot", POSITION_COLUMNS, ("listing_id",), "trade_date, listing_id"),
    "equity": ("equity_point", EQUITY_COLUMNS, (), "point_seq, trade_date"),
    "deviations": ("execution_deviation", DEVIATION_COLUMNS, ("reason",), "seq"),
    "validations": ("validation_result", VALIDATION_COLUMNS, ("status",), "check_id"),
    "allocations": ("trade_fill_allocation", ALLOCATION_COLUMNS, (), "trade_id, fill_id"),
}

EVALUATION_SUMMARY_COLUMNS = (
    "evaluation_run_id",
    "strategy_run_id",
    "price_convention",
    "reference_basis",
    "universe_tag",
    "universe_size",
    "start_date",
    "end_date",
    "observation_start_date",
    "observation_end_date",
    "signal_count",
    "row_count",
    "replayability",
    "created_at",
)


def _currency(value: Any) -> Any:
    return value


def _rows(cursor: Any, columns: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {name: value for name, value in zip(columns, row, strict=True)}
        for row in cursor.fetchall()
    ]


def query_backtest_runs(
    db_url: str,
    *,
    limit: int,
    offset: int,
    strategy_run_id: str | None = None,
) -> list[dict[str, Any]]:
    query = (
        f"SELECT {', '.join(f'br.{c}' for c in RUN_SUMMARY_COLUMNS)} "
        "FROM backtest.backtest_run br "
    )
    params: list[Any] = []
    if strategy_run_id is not None:
        query += "WHERE br.strategy_run_id = %s "
        params.append(strategy_run_id)
    query += "ORDER BY br.created_at DESC, br.backtest_run_id LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    with psycopg.connect(db_url) as conn:
        return _rows(conn.execute(query, params), RUN_SUMMARY_COLUMNS)


def query_backtest_run(db_url: str, backtest_run_id: str) -> dict[str, Any] | None:
    columns = RUN_DETAIL_COLUMNS + (
        "execution_engine", "execution_semantics", "fill_policy", "signal_count",
        "order_count", "fill_count", "rejected_count", "trade_count",
        "exit_event_count", "deviation_count", "equity_point_count",
        "ledger_entry_count", "result_content_hash", "input_fingerprints",
        "finished_at", "published_at",
    )
    with psycopg.connect(db_url) as conn:
        cur = conn.execute(
            f"SELECT {', '.join(f'br.{c}' for c in RUN_DETAIL_COLUMNS)}, "
            "rm.execution_engine, rm.execution_semantics, rm.fill_policy, "
            "rm.signal_count, rm.order_count, rm.fill_count, rm.rejected_count, "
            "rm.trade_count, rm.exit_event_count, rm.deviation_count, "
            "rm.equity_point_count, rm.ledger_entry_count, rm.result_content_hash, "
            "rm.input_fingerprints, rm.finished_at, rm.published_at "
            "FROM backtest.backtest_run br "
            "LEFT JOIN backtest.run_manifest rm USING (backtest_run_id) "
            "WHERE br.backtest_run_id = %s",
            (backtest_run_id,),
        )
        rows = _rows(cur, columns)
    return rows[0] if rows else None


def query_run_manifest(db_url: str, backtest_run_id: str) -> dict[str, Any] | None:
    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            "SELECT manifest, input_fingerprints, execution_engine, "
            "execution_semantics, fill_policy, result_content_hash, finished_at, "
            "published_at FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "manifest": row[0],
        "input_fingerprints": row[1],
        "execution_engine": row[2],
        "execution_semantics": row[3],
        "fill_policy": row[4],
        "result_content_hash": row[5],
        "finished_at": row[6],
        "published_at": row[7],
    }


def query_execution_facts(
    db_url: str,
    backtest_run_id: str,
    fact: str,
    *,
    limit: int,
    offset: int,
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if fact not in FACT_QUERIES:
        raise ValueError(
            f"unknown fact {fact!r}; expected one of {sorted(FACT_QUERIES)}"
        )
    table, columns, allowed_filters, order_by = FACT_QUERIES[fact]
    where = ["backtest_run_id = %s"]
    params: list[Any] = [backtest_run_id]
    for key, value in (filters or {}).items():
        if value is None:
            continue
        if key not in allowed_filters:
            raise ValueError(
                f"fact {fact!r} cannot be filtered by {key!r}; "
                f"allowed: {list(allowed_filters)}"
            )
        where.append(f"{key} = %s")
        params.append(value)
    params.extend([limit, offset])
    query = (
        f"SELECT {', '.join(columns)} FROM backtest.{table} "
        f"WHERE {' AND '.join(where)} ORDER BY {order_by} LIMIT %s OFFSET %s"
    )
    with psycopg.connect(db_url) as conn:
        return _rows(conn.execute(query, params), columns)


def query_execution_fact_counts(db_url: str, backtest_run_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    with psycopg.connect(db_url) as conn:
        for fact, (table, _, _, _) in FACT_QUERIES.items():
            row = conn.execute(
                f"SELECT count(*) FROM backtest.{table} WHERE backtest_run_id = %s",
                (backtest_run_id,),
            ).fetchone()
            counts[fact] = int(row[0]) if row is not None else 0
    return counts


def query_signal_evaluations(
    db_url: str,
    *,
    limit: int,
    offset: int,
    strategy_run_id: str | None = None,
) -> list[dict[str, Any]]:
    query = (
        f"SELECT {', '.join(EVALUATION_SUMMARY_COLUMNS)} "
        "FROM backtest.signal_evaluation_run "
    )
    params: list[Any] = []
    if strategy_run_id is not None:
        query += "WHERE strategy_run_id = %s "
        params.append(strategy_run_id)
    query += "ORDER BY created_at DESC, evaluation_run_id LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    with psycopg.connect(db_url) as conn:
        return _rows(conn.execute(query, params), EVALUATION_SUMMARY_COLUMNS)


def query_signal_evaluation(
    db_url: str, evaluation_run_id: str
) -> dict[str, Any] | None:
    with psycopg.connect(db_url) as conn:
        head = conn.execute(
            f"SELECT {', '.join(EVALUATION_SUMMARY_COLUMNS)}, horizons, "
            "strategy_run_schema_version, strategy_run_content_hash, "
            "input_fingerprint, result_content_hash, event_evaluation "
            "FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
            (evaluation_run_id,),
        ).fetchone()
        if head is None:
            return None
        columns = EVALUATION_SUMMARY_COLUMNS + (
            "horizons", "strategy_run_schema_version", "strategy_run_content_hash",
            "input_fingerprint", "result_content_hash", "event_evaluation",
        )
        detail = {name: value for name, value in zip(columns, head, strict=True)}
        summary_columns = (
            "horizon_days", "sample_count", "excluded_count", "mean_return",
            "median_return", "win_rate", "min_return", "max_return", "exclusions",
        )
        detail["summaries"] = _rows(
            conn.execute(
                f"SELECT {', '.join(summary_columns)} "
                "FROM backtest.signal_evaluation_summary WHERE evaluation_run_id = %s "
                "ORDER BY horizon_days",
                (evaluation_run_id,),
            ),
            summary_columns,
        )
    return detail


def query_forward_returns(
    db_url: str,
    evaluation_run_id: str,
    *,
    limit: int,
    offset: int,
    horizon_days: int | None = None,
    status: str | None = None,
    listing_id: str | None = None,
) -> list[dict[str, Any]]:
    columns = (
        "signal_id", "horizon_days", "listing_id", "signal_date", "signal_type",
        "status", "reference_date", "reference_price", "observation_date",
        "observation_price", "forward_return",
    )
    where = ["evaluation_run_id = %s"]
    params: list[Any] = [evaluation_run_id]
    if horizon_days is not None:
        where.append("horizon_days = %s")
        params.append(horizon_days)
    if status is not None:
        where.append("status = %s")
        params.append(status)
    if listing_id is not None:
        where.append("listing_id = %s")
        params.append(listing_id)
    params.extend([limit, offset])
    query = (
        f"SELECT {', '.join(columns)} FROM backtest.signal_forward_return "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY signal_date, listing_id, horizon_days, signal_id LIMIT %s OFFSET %s"
    )
    with psycopg.connect(db_url) as conn:
        return _rows(conn.execute(query, params), columns)


__all__ = [
    "EVALUATION_SUMMARY_COLUMNS",
    "FACT_QUERIES",
    "query_backtest_run",
    "query_backtest_runs",
    "query_execution_fact_counts",
    "query_execution_facts",
    "query_forward_returns",
    "query_run_manifest",
    "query_signal_evaluation",
    "query_signal_evaluations",
]
