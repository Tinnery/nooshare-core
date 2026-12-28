"""Persist a canonical BacktestResult as the full backtest.* event chain.

Backtest owns the logical facts; nooshare-warehouse owns the physical tables
(revision 0008). This module is the only writer of those tables, and it writes
once: a completed run is immutable, so publication is insert-only and happens in
a single transaction together with the run identity, the manifest and the
validation outcomes. A partially written run would be worse than no run.

Mapping rules that matter for auditability:
  - every fact row carries its ``backtest_run_id``, so no fact can be orphaned;
  - ``listing_id`` is a Marketdata Listing UUID. The canonical Host path uses
    listing ids as kernel symbols; anything else is a programming error and is
    raised, never coerced or stored as a bare code;
  - money crosses the float kernel boundary through ``accounting.money.D``;
  - rejected orders, deviations, abandoned exits and FAILed checks are written
    as rows — absence of a row must never read as "nothing went wrong".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.domain.models import BacktestResult
from nooshare_core.backtest.historical_runtime.db_fact_digest import (
    DB_FACT_DIGEST_VERSION,
    digest_from_result,
)
from nooshare_core.backtest.historical_runtime.manifest import RunManifest, result_content_hash
from nooshare_core.backtest.historical_runtime.models import BacktestRun
from nooshare_core.backtest.historical_runtime.pg import (
    RunConflictError,
    RunPublication,
    build_run_publish_rows,
)
from nooshare_core.backtest.historical_runtime.validation import CheckOutcome
from nooshare_core.warehouse.repositories.backtest.backtest_persistence import (
    RunRecordConflictError,
    insert_execution_fact_rows,
    publish_backtest_run_bundle,
)


@dataclass(frozen=True)
class FactCounts:
    """How many rows each fact table received for one run."""

    orders: int = 0
    fills: int = 0
    trades: int = 0
    allocations: int = 0
    exit_events: int = 0
    ledger_entries: int = 0
    position_snapshots: int = 0
    equity_points: int = 0
    deviations: int = 0
    validations: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "orders": self.orders,
            "fills": self.fills,
            "trades": self.trades,
            "allocations": self.allocations,
            "exit_events": self.exit_events,
            "ledger_entries": self.ledger_entries,
            "position_snapshots": self.position_snapshots,
            "equity_points": self.equity_points,
            "deviations": self.deviations,
            "validations": self.validations,
        }


def _day(value: int) -> date:
    return date(value // 10000, (value // 100) % 100, value % 100)


def _listing(symbol: str) -> uuid.UUID:
    try:
        return uuid.UUID(symbol)
    except (ValueError, AttributeError, TypeError) as exc:  # pragma: no cover - guard
        raise ValueError(
            f"kernel symbol {symbol!r} is not a Marketdata listing UUID; the "
            "canonical Host path keys positions by listing_id, so a bare code "
            "cannot be persisted as an execution fact"
        ) from exc


def build_execution_fact_rows(
    *,
    backtest_run_id: str,
    result: BacktestResult,
    initial_cash: Decimal,
    checks: list[CheckOutcome] | None = None,
) -> tuple[dict[str, list[tuple[Any, ...]]], FactCounts]:
    """Map a canonical result onto primitive rows for Warehouse persistence."""
    checks = checks or []
    trade_listing = {t.trade_id: t.symbol for t in result.trades}

    order_rows = [
        (
            o.order_id,
            backtest_run_id,
            _listing(o.symbol),
            o.side,
            o.status,
            o.reason,
            o.requested_shares,
            o.filled_shares,
            D(o.target_weight),
            _day(o.decision_date or o.date),
            _day(o.date),
            o.signal_id,
            o.trade_id,
            o.exit_event_id,
            o.trigger_type,
            None if o.trigger_price is None else D(o.trigger_price),
            o.timestamp,
        )
        for o in result.orders
    ]
    fill_rows = [
        (
            f.fill_id,
            f.order_id,
            backtest_run_id,
            _listing(f.symbol),
            f.side,
            f.shares,
            D(f.price),
            D(f.commission),
            D(f.stamp_duty),
            D(f.transfer_fee),
            D(f.slippage),
            D(f.net_cash),
            _day(f.date),
            seq,
            f.trade_id,
            f.exit_event_id,
            f.timestamp,
        )
        for seq, f in enumerate(result.fills)
    ]
    trade_rows = [
        (
            t.trade_id,
            backtest_run_id,
            _listing(t.symbol),
            t.initial_signal_id,
            _day(t.opened_date),
            None if t.closed_date is None else _day(t.closed_date),
            t.status,
            t.entry_qty,
            t.exit_qty,
            t.open_qty,
            D(t.avg_entry_price),
            D(t.avg_exit_price),
            D(t.gross_pnl),
            D(t.net_pnl),
            D(t.gross_return),
            D(t.net_return),
            D(t.total_cost),
            t.holding_days,
            t.exit_reason,
        )
        for t in result.trades
    ]
    allocation_rows = [
        (
            a.trade_id,
            a.fill_id,
            a.allocation_role,
            backtest_run_id,
            a.allocated_qty,
        )
        for a in result.trade_fill_allocations
    ]
    exit_rows = [
        (
            e.exit_event_id,
            backtest_run_id,
            e.trade_id,
            _listing(trade_listing[e.trade_id]) if e.trade_id in trade_listing else None,
            _day(e.decision_date),
            e.reason,
            D(e.reference_price),
            D(e.stop_price),
            D(e.take_price),
            e.status,
            e.trigger_type,
            e.timestamp,
        )
        for e in result.exit_events
    ]
    ledger_rows = []
    balance = D(initial_cash)
    for seq, entry in enumerate(result.ledger):
        delta = D(entry.cash_delta)
        balance += delta
        ledger_rows.append(
            (
                backtest_run_id,
                seq,
                _day(entry.date),
                entry.kind,
                _listing(entry.symbol) if entry.symbol else None,
                entry.shares,
                delta,
                balance,
                entry.note,
                entry.timestamp,
            )
        )
    position_rows = [
        (
            backtest_run_id,
            _day(s.date),
            _listing(s.symbol),
            s.shares,
            D(s.avg_cost),
            D(s.last_price),
            D(s.market_value),
            bool(s.price_stale),
        )
        for s in result.positions
    ]
    equity_rows = [
        (
            backtest_run_id,
            _day(p.date),
            seq,
            D(p.cash),
            D(p.market_value),
            D(p.total_asset),
            D(p.nav),
            D(p.cumulative_return),
        )
        for seq, p in enumerate(result.equity_curve)
    ]
    deviation_rows = [
        (
            backtest_run_id,
            seq,
            _day(d.date),
            _listing(d.symbol),
            D(d.target_weight),
            d.target_shares,
            d.filled_shares,
            d.reason,
        )
        for seq, d in enumerate(result.deviations)
    ]
    validation_rows = [
        (
            backtest_run_id,
            c.check_id,
            c.status,
            c.expected,
            c.actual,
            c.message,
        )
        for c in checks
    ]
    rows = {
        "orders": order_rows,
        "fills": fill_rows,
        "trades": trade_rows,
        "allocations": allocation_rows,
        "exit_events": exit_rows,
        "cash_ledger": ledger_rows,
        "positions": position_rows,
        "equity": equity_rows,
        "deviations": deviation_rows,
        "validations": validation_rows,
    }
    counts = FactCounts(
        orders=len(order_rows),
        fills=len(fill_rows),
        trades=len(trade_rows),
        allocations=len(allocation_rows),
        exit_events=len(exit_rows),
        ledger_entries=len(ledger_rows),
        position_snapshots=len(position_rows),
        equity_points=len(equity_rows),
        deviations=len(deviation_rows),
        validations=len(validation_rows),
    )
    return rows, counts


def write_execution_facts(
    db_url: str,
    *,
    backtest_run_id: str,
    result: BacktestResult,
    initial_cash: Decimal,
    checks: list[CheckOutcome] | None = None,
) -> FactCounts:
    """Persist the full event chain for an already-published run."""
    rows, counts = build_execution_fact_rows(
        backtest_run_id=backtest_run_id,
        result=result,
        initial_cash=initial_cash,
        checks=checks,
    )
    insert_execution_fact_rows(db_url, rows)
    return counts


def publish_run(
    db_url: str,
    run: BacktestRun,
    manifest: RunManifest,
    result: BacktestResult | None = None,
    checks: list[CheckOutcome] | None = None,
    *,
    initial_cash: Decimal | None = None,
) -> tuple[RunPublication, FactCounts]:
    """Atomically publish a run: identity + manifest + event chain + validation.

    ``result`` is optional so a legacy minimal run (which produces no event
    chain) can still be published through the same entry point; when it is
    present, the full canonical chain is written in the same transaction.
    """
    if result is not None:
        manifest.db_fact_digest = digest_from_result(manifest, result, checks or [])
        manifest.db_fact_digest_version = DB_FACT_DIGEST_VERSION
    digest = result_content_hash(manifest, result, checks)
    run_row, manifest_row = build_run_publish_rows(run, manifest, digest)
    fact_rows = None
    counts = FactCounts()
    if result is not None:
        fact_rows, counts = build_execution_fact_rows(
            backtest_run_id=manifest.backtest_run_id,
            result=result,
            initial_cash=(
                Decimal(manifest.initial_cash) if initial_cash is None else initial_cash
            ),
            checks=checks,
        )
    try:
        outcome = publish_backtest_run_bundle(
            db_url,
            backtest_run_id=manifest.backtest_run_id,
            digest=digest,
            run_row=run_row,
            manifest_row=manifest_row,
            fact_rows=fact_rows,
        )
    except RunRecordConflictError as exc:
        raise RunConflictError(str(exc)) from exc
    if outcome == "duplicate":
        return RunPublication(manifest.backtest_run_id, "duplicate", digest), FactCounts()
    return RunPublication(manifest.backtest_run_id, "published", digest), counts


__all__ = [
    "FactCounts",
    "build_execution_fact_rows",
    "publish_run",
    "write_execution_facts",
]
