"""G8 — versioned digest of the facts actually persisted in ``backtest.*``.

This is deliberately separate from ``result_content_hash``. The latter covers
the complete in-memory ``BacktestResult`` (including metadata, metrics and
disclosure that the database does not store verbatim). ``db_fact_digest`` is a
projection over the persisted event families only. It is computed from the
canonical result at publication, frozen in the manifest, and later recomputed
from database rows by ``verify_db_fact_digest``.

A PASS therefore means: the persisted rows still match the facts that were
published. It does not claim that the full in-memory result is byte-identical,
and must never be reported as ``result_content_hash`` verification.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.domain.models import BacktestResult
from nooshare_core.backtest.historical_runtime.manifest import RunManifest
from nooshare_core.backtest.historical_runtime.validation import CheckOutcome
from nooshare_core.warehouse.repositories.backtest.backtest_fact_reads import (
    FACT_QUERIES,
    read_db_fact_bundle,
)

DB_FACT_DIGEST_VERSION = 1

PASS = "PASS"
FAIL = "FAIL"
NOT_VERIFIABLE = "NOT_VERIFIABLE"


def _num(value: object | None) -> str | None:
    """Canonical decimal string: numeric value without storage padding."""
    return None if value is None else format(D(value).normalize(), "f")


def _date_int(value: int | None) -> str | None:
    if value is None:
        return None
    return date(value // 10000, value // 100 % 100, value % 100).isoformat()


def _date_obj(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _dt(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _lid(value: object | None) -> str | None:
    return None if value is None else str(value)


def _run_summary(manifest: RunManifest) -> dict[str, str | None]:
    return {
        "initial_cash": _num(manifest.initial_cash),
        "final_cash": _num(manifest.final_cash),
        "final_equity": _num(manifest.final_equity),
    }


def _order_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "order_id": o.order_id,
            "listing_id": o.symbol,
            "side": o.side,
            "status": o.status,
            "reason": o.reason,
            "requested_shares": o.requested_shares,
            "filled_shares": o.filled_shares,
            "target_weight": _num(o.target_weight),
            "decision_date": _date_int(o.decision_date),
            "execution_date": _date_int(o.date),
            "signal_id": o.signal_id,
            "trade_id": o.trade_id,
            "exit_event_id": o.exit_event_id,
            "trigger_type": o.trigger_type,
            "trigger_price": _num(o.trigger_price),
            "intraday_timestamp": _dt(o.timestamp),
        }
        for o in result.orders
    ]


def _fill_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "fill_id": f.fill_id,
            "order_id": f.order_id,
            "listing_id": f.symbol,
            "side": f.side,
            "shares": f.shares,
            "price": _num(f.price),
            "commission": _num(f.commission),
            "stamp_duty": _num(f.stamp_duty),
            "transfer_fee": _num(f.transfer_fee),
            "slippage": _num(f.slippage),
            "net_cash": _num(f.net_cash),
            "trade_date": _date_int(f.date),
            "fill_seq": seq,
            "trade_id": f.trade_id,
            "exit_event_id": f.exit_event_id,
            "intraday_timestamp": _dt(f.timestamp),
        }
        for seq, f in enumerate(result.fills)
    ]


def _trade_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "trade_id": t.trade_id,
            "listing_id": t.symbol,
            "initial_signal_id": t.initial_signal_id,
            "opened_date": _date_int(t.opened_date),
            "closed_date": _date_int(t.closed_date),
            "status": t.status,
            "entry_qty": t.entry_qty,
            "exit_qty": t.exit_qty,
            "open_qty": t.open_qty,
            "avg_entry_price": _num(t.avg_entry_price),
            "avg_exit_price": _num(t.avg_exit_price),
            "gross_pnl": _num(t.gross_pnl),
            "net_pnl": _num(t.net_pnl),
            "gross_return": _num(t.gross_return),
            "net_return": _num(t.net_return),
            "total_cost": _num(t.total_cost),
            "holding_days": t.holding_days,
            "exit_reason": t.exit_reason,
        }
        for t in result.trades
    ]


def _allocation_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "trade_id": a.trade_id,
            "fill_id": a.fill_id,
            "allocation_role": a.allocation_role,
            "allocated_qty": a.allocated_qty,
        }
        for a in result.trade_fill_allocations
    ]


def _exit_rows(result: BacktestResult) -> list[dict[str, Any]]:
    trade_listing = {t.trade_id: t.symbol for t in result.trades}
    return [
        {
            "exit_event_id": e.exit_event_id,
            "trade_id": e.trade_id,
            "listing_id": trade_listing.get(e.trade_id),
            "decision_date": _date_int(e.decision_date),
            "reason": e.reason,
            "reference_price": _num(e.reference_price),
            "stop_price": _num(e.stop_price),
            "take_price": _num(e.take_price),
            "status": e.status,
            "trigger_type": e.trigger_type,
            "triggered_at": _dt(e.timestamp),
        }
        for e in result.exit_events
    ]


def _ledger_rows(
    result: BacktestResult, manifest: RunManifest
) -> list[dict[str, Any]]:
    balance = D(manifest.initial_cash)
    rows = []
    for seq, entry in enumerate(result.ledger):
        delta = D(entry.cash_delta)
        balance += delta
        rows.append(
            {
                "seq": seq,
                "trade_date": _date_int(entry.date),
                "kind": entry.kind,
                "listing_id": entry.symbol or None,
                "shares": entry.shares,
                "cash_delta": _num(delta),
                "balance_after": _num(balance),
                "note": entry.note,
                "intraday_timestamp": _dt(entry.timestamp),
            }
        )
    return rows


def _position_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "trade_date": _date_int(p.date),
            "listing_id": p.symbol,
            "shares": p.shares,
            "avg_cost": _num(p.avg_cost),
            "last_price": _num(p.last_price),
            "market_value": _num(p.market_value),
            "price_stale": bool(p.price_stale),
        }
        for p in result.positions
    ]


def _equity_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "trade_date": _date_int(p.date),
            "point_seq": seq,
            "cash": _num(p.cash),
            "market_value": _num(p.market_value),
            "total_asset": _num(p.total_asset),
            "nav": _num(p.nav),
            "cumulative_return": _num(p.cumulative_return),
        }
        for seq, p in enumerate(result.equity_curve)
    ]


def _deviation_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "seq": seq,
            "trade_date": _date_int(d.date),
            "listing_id": d.symbol,
            "target_weight": _num(d.target_weight),
            "target_shares": d.target_shares,
            "filled_shares": d.filled_shares,
            "reason": d.reason,
        }
        for seq, d in enumerate(result.deviations)
    ]


def _validation_rows(checks: Iterable[CheckOutcome]) -> list[dict[str, Any]]:
    return [
        {
            "check_id": c.check_id,
            "status": c.status,
            "expected": c.expected,
            "actual": c.actual,
            "message": c.message,
        }
        for c in checks
    ]


_SORT_KEYS = {
    "orders": ("execution_date", "order_id"),
    "fills": ("trade_date", "fill_seq", "fill_id"),
    "trades": ("opened_date", "trade_id"),
    "allocations": ("trade_id", "fill_id"),
    "exit_events": ("decision_date", "exit_event_id"),
    "cash_ledger": ("seq",),
    "positions": ("trade_date", "listing_id"),
    "equity": ("point_seq", "trade_date"),
    "deviations": ("seq",),
    "validations": ("check_id",),
}


def _sort_rows(name: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = _SORT_KEYS[name]
    return sorted(rows, key=lambda row: tuple(str(row[key]) for key in keys))


def canonical_db_payload(
    *,
    manifest: RunManifest,
    facts: dict[str, list[dict[str, Any]]],
) -> str:
    payload = {
        "version": DB_FACT_DIGEST_VERSION,
        "run_summary": _run_summary(manifest),
        **{name: _sort_rows(name, facts[name]) for name in _SORT_KEYS},
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest_from_result(
    manifest: RunManifest,
    result: BacktestResult,
    checks: Iterable[CheckOutcome],
) -> str:
    facts = {
        "orders": _order_rows(result),
        "fills": _fill_rows(result),
        "trades": _trade_rows(result),
        "allocations": _allocation_rows(result),
        "exit_events": _exit_rows(result),
        "cash_ledger": _ledger_rows(result, manifest),
        "positions": _position_rows(result),
        "equity": _equity_rows(result),
        "deviations": _deviation_rows(result),
        "validations": _validation_rows(checks),
    }
    canonical = canonical_db_payload(manifest=manifest, facts=facts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DbDigestReport:
    status: str
    expected: str | None
    actual: str | None
    reason: str = ""

    @property
    def passed(self) -> bool:
        return self.status == PASS


def _normalize_rows(facts: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Convert DB values to the same JSON-safe primitives as digest_from_result."""
    normalized: dict[str, list[dict[str, Any]]] = {}
    for family, rows in facts.items():
        normalized[family] = []
        for row in rows:
            item: dict[str, Any] = {}
            for key, value in row.items():
                if isinstance(value, Decimal):
                    item[key] = _num(value)
                elif isinstance(value, (date, datetime)):
                    item[key] = value.isoformat()
                elif isinstance(value, uuid.UUID):
                    item[key] = str(value)
                else:
                    item[key] = value
            normalized[family].append(item)
    return normalized


def verify_db_fact_digest(db_url: str, backtest_run_id: str) -> DbDigestReport:
    """Recompute the persisted-fact digest from DB rows and compare the manifest."""
    stored, run, facts = read_db_fact_bundle(db_url, backtest_run_id)
    if stored is None:
        return DbDigestReport(FAIL, None, None, "run manifest not found")
    expected = stored.get("db_fact_digest")
    version = stored.get("db_fact_digest_version")
    if expected is None or version != DB_FACT_DIGEST_VERSION:
        return DbDigestReport(
            NOT_VERIFIABLE,
            expected,
            None,
            f"manifest has no db_fact_digest version {DB_FACT_DIGEST_VERSION}",
        )
    if run is None:
        return DbDigestReport(FAIL, expected, None, "backtest run not found")
    summary = {
        "initial_cash": _num(run[0]),
        "final_cash": _num(run[1]),
        "final_equity": _num(run[2]),
    }
    normalized = _normalize_rows(facts)
    payload = {
        "version": DB_FACT_DIGEST_VERSION,
        "run_summary": summary,
        **{name: normalized[name] for name in FACT_QUERIES},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if actual == expected:
        return DbDigestReport(PASS, expected, actual)
    return DbDigestReport(FAIL, expected, actual, "persisted facts do not match manifest")

__all__ = [
    "DB_FACT_DIGEST_VERSION",
    "DbDigestReport",
    "digest_from_result",
    "verify_db_fact_digest",
]
