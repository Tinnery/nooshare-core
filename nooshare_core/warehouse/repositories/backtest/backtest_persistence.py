"""Atomic PostgreSQL publication of Backtest runs and their fact chain."""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.types.json import Jsonb


class RunRecordConflictError(RuntimeError):
    """An existing backtest_run_id was re-published with different content."""

    def __init__(self, backtest_run_id: str, stored_hash: str, new_hash: str) -> None:
        self.backtest_run_id = backtest_run_id
        self.stored_hash = stored_hash
        self.new_hash = new_hash
        super().__init__(
            f"backtest_run_id {backtest_run_id!r} is already published with "
            f"different content (stored={str(stored_hash)[:12]} "
            f"new={new_hash[:12]}); a completed run is immutable — use a new run id"
        )


_FACT_INSERTS: dict[str, str] = {
    "orders": """
        INSERT INTO backtest.order_event (
            order_id, backtest_run_id, listing_id, side, status, reason,
            requested_shares, filled_shares, target_weight, decision_date,
            execution_date, signal_id, trade_id, exit_event_id, trigger_type,
            trigger_price, intraday_timestamp
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "fills": """
        INSERT INTO backtest.fill_event (
            fill_id, order_id, backtest_run_id, listing_id, side, shares, price,
            commission, stamp_duty, transfer_fee, slippage, net_cash, trade_date,
            fill_seq, trade_id, exit_event_id, intraday_timestamp
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "trades": """
        INSERT INTO backtest.trade_lifecycle (
            trade_id, backtest_run_id, listing_id, initial_signal_id, opened_date,
            closed_date, status, entry_qty, exit_qty, open_qty, avg_entry_price,
            avg_exit_price, gross_pnl, net_pnl, gross_return, net_return,
            total_cost, holding_days, exit_reason
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                  %s, %s, %s)
    """,
    "allocations": """
        INSERT INTO backtest.trade_fill_allocation (
            trade_id, fill_id, allocation_role, backtest_run_id, allocated_qty
        ) VALUES (%s, %s, %s, %s, %s)
    """,
    "exit_events": """
        INSERT INTO backtest.exit_event (
            exit_event_id, backtest_run_id, trade_id, listing_id, decision_date,
            reason, reference_price, stop_price, take_price, status, trigger_type,
            triggered_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "cash_ledger": """
        INSERT INTO backtest.cash_ledger (
            backtest_run_id, seq, trade_date, kind, listing_id, shares, cash_delta,
            balance_after, note, intraday_timestamp
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "positions": """
        INSERT INTO backtest.position_snapshot (
            backtest_run_id, trade_date, listing_id, shares, avg_cost, last_price,
            market_value, price_stale
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "equity": """
        INSERT INTO backtest.equity_point (
            backtest_run_id, trade_date, point_seq, cash, market_value, total_asset,
            nav, cumulative_return
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "deviations": """
        INSERT INTO backtest.execution_deviation (
            backtest_run_id, seq, trade_date, listing_id, target_weight,
            target_shares, filled_shares, reason
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """,
    "validations": """
        INSERT INTO backtest.validation_result (
            backtest_run_id, check_id, status, expected, actual, message, validated_at
        ) VALUES (%s, %s, %s, %s, %s, %s, now())
    """,
}


def publish_backtest_run_bundle(
    db_url: str,
    *,
    backtest_run_id: str,
    digest: str,
    run_row: tuple[Any, ...],
    manifest_row: tuple[Any, ...],
    fact_rows: dict[str, list[tuple[Any, ...]]] | None = None,
) -> str:
    """Insert identity + manifest + fact rows in one transaction.

    Returns ``"published"`` or ``"duplicate"``. Conflicting content raises
    ``RunRecordConflictError`` before any write.
    """
    with psycopg.connect(db_url) as conn:
        existing = conn.execute(
            "SELECT result_content_hash FROM backtest.run_manifest "
            "WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()
        if existing is not None:
            if existing[0] == digest:
                return "duplicate"
            raise RunRecordConflictError(backtest_run_id, str(existing[0]), digest)

        conn.execute(
            """
            INSERT INTO backtest.backtest_run (
                backtest_run_id, strategy_run_id, strategy_run_schema_version,
                strategy_run_content_hash, plugin_artifact_hash, strategy_repo_commit,
                listing_id, universe_fingerprint, universe_size,
                start_date, end_date, initial_cash, final_cash, final_equity,
                total_return, market_data_fingerprint, signal_dataset_fingerprint,
                replayability, created_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()
            )
            """,
            run_row,
        )
        (
            manifest_run_id,
            manifest_doc,
            input_fingerprints,
            signal_count,
            order_count,
            fill_count,
            rejected_count,
            trade_count,
            exit_event_count,
            deviation_count,
            equity_point_count,
            ledger_entry_count,
            execution_engine,
            execution_semantics,
            fill_policy,
            result_digest,
            finished_at,
        ) = manifest_row
        conn.execute(
            """
            INSERT INTO backtest.run_manifest (
                backtest_run_id, manifest, input_fingerprints,
                signal_count, order_count, fill_count, rejected_count,
                trade_count, exit_event_count, deviation_count,
                equity_point_count, ledger_entry_count,
                execution_engine, execution_semantics, fill_policy,
                result_content_hash, finished_at, published_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            """,
            (
                manifest_run_id,
                Jsonb(manifest_doc),
                Jsonb(input_fingerprints),
                signal_count,
                order_count,
                fill_count,
                rejected_count,
                trade_count,
                exit_event_count,
                deviation_count,
                equity_point_count,
                ledger_entry_count,
                execution_engine,
                Jsonb(execution_semantics) if execution_semantics else None,
                fill_policy,
                result_digest,
                finished_at,
            ),
        )
        if fact_rows:
            with conn.cursor() as cur:
                for family, sql in _FACT_INSERTS.items():
                    rows = fact_rows.get(family)
                    if rows:
                        cur.executemany(sql, rows)
        conn.commit()
    return "published"


def insert_execution_fact_rows(
    db_url: str, fact_rows: dict[str, list[tuple[Any, ...]]]
) -> None:
    """Insert already-mapped fact rows for an existing published run."""
    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            for family, sql in _FACT_INSERTS.items():
                rows = fact_rows.get(family)
                if rows:
                    cur.executemany(sql, rows)
        conn.commit()


__all__ = [
    "RunRecordConflictError",
    "insert_execution_fact_rows",
    "publish_backtest_run_bundle",
]
