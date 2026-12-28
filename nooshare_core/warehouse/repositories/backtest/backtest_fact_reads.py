"""Raw PostgreSQL reads used for persisted-fact digest verification."""

from __future__ import annotations

from typing import Any

import psycopg

FACT_QUERIES = {
    "orders": (
        "order_event",
        (
            "order_id", "listing_id", "side", "status", "reason",
            "requested_shares", "filled_shares", "target_weight", "decision_date",
            "execution_date", "signal_id", "trade_id", "exit_event_id",
            "trigger_type", "trigger_price", "intraday_timestamp",
        ),
        "execution_date, order_id",
    ),
    "fills": (
        "fill_event",
        (
            "fill_id", "order_id", "listing_id", "side", "shares", "price",
            "commission", "stamp_duty", "transfer_fee", "slippage", "net_cash",
            "trade_date", "fill_seq", "trade_id", "exit_event_id",
            "intraday_timestamp",
        ),
        "trade_date, fill_seq, fill_id",
    ),
    "trades": (
        "trade_lifecycle",
        (
            "trade_id", "listing_id", "initial_signal_id", "opened_date",
            "closed_date", "status", "entry_qty", "exit_qty", "open_qty",
            "avg_entry_price", "avg_exit_price", "gross_pnl", "net_pnl",
            "gross_return", "net_return", "total_cost", "holding_days", "exit_reason",
        ),
        "opened_date, trade_id",
    ),
    "allocations": (
        "trade_fill_allocation",
        ("trade_id", "fill_id", "allocation_role", "allocated_qty"),
        "trade_id, fill_id",
    ),
    "exit_events": (
        "exit_event",
        (
            "exit_event_id", "trade_id", "listing_id", "decision_date", "reason",
            "reference_price", "stop_price", "take_price", "status", "trigger_type",
            "triggered_at",
        ),
        "decision_date, exit_event_id",
    ),
    "cash_ledger": (
        "cash_ledger",
        (
            "seq", "trade_date", "kind", "listing_id", "shares", "cash_delta",
            "balance_after", "note", "intraday_timestamp",
        ),
        "seq",
    ),
    "positions": (
        "position_snapshot",
        (
            "trade_date", "listing_id", "shares", "avg_cost", "last_price",
            "market_value", "price_stale",
        ),
        "trade_date, listing_id",
    ),
    "equity": (
        "equity_point",
        (
            "trade_date", "point_seq", "cash", "market_value", "total_asset",
            "nav", "cumulative_return",
        ),
        "point_seq, trade_date",
    ),
    "deviations": (
        "execution_deviation",
        (
            "seq", "trade_date", "listing_id", "target_weight", "target_shares",
            "filled_shares", "reason",
        ),
        "seq",
    ),
    "validations": (
        "validation_result",
        ("check_id", "status", "expected", "actual", "message"),
        "check_id",
    ),
}


def read_db_fact_bundle(
    db_url: str, backtest_run_id: str
) -> tuple[dict[str, Any] | None, tuple | None, dict[str, list[dict[str, Any]]]]:
    """Read manifest, run summary and every persisted fact family."""
    with psycopg.connect(db_url) as conn:
        manifest_row = conn.execute(
            "SELECT manifest FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()
        if manifest_row is None:
            return None, None, {}
        stored = manifest_row[0] or {}
        run = conn.execute(
            "SELECT initial_cash, final_cash, final_equity FROM backtest.backtest_run "
            "WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()
        facts: dict[str, list[dict[str, Any]]] = {}
        for name, (table, columns, order_by) in FACT_QUERIES.items():
            rows = conn.execute(
                f"SELECT {', '.join(columns)} FROM backtest.{table} "  # noqa: S608
                f"WHERE backtest_run_id = %s ORDER BY {order_by}",
                (backtest_run_id,),
            ).fetchall()
            facts[name] = [dict(zip(columns, row, strict=True)) for row in rows]
    return stored, run, facts


__all__ = ["FACT_QUERIES", "read_db_fact_bundle"]
