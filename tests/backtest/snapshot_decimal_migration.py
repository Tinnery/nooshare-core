"""Deterministic result snapshot for the float->Decimal migration.

Long-lived test asset: run the same fixed scenarios before and after the type
migration and compare every numeric leaf. Floats are exported through ``str``
so the pre-migration (float) and post-migration (Decimal) snapshots share one
format; comparison normalizes both sides with q6 (the migration's stated
money precision) and reports every field that still differs.

CLI:
    .venv/bin/python -m tests.snapshot_decimal_migration dump /tmp/pre.json
    .venv/bin/python -m tests.snapshot_decimal_migration dump /tmp/post.json
    .venv/bin/python -m tests.snapshot_decimal_migration compare /tmp/pre.json /tmp/post.json
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from nooshare_core.backtest.api.api import run_backtest
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio
from nooshare_core.backtest.domain.rules import RuleSet, limit_prices

Q6 = Decimal("0.000001")
SYM = "sh600000"
SYM_B = "sh600001"


def _bar(
    date: int,
    symbol: str = SYM,
    *,
    o: float = 10.0,
    c: float = 10.5,
    h: float | None = None,
    l: float | None = None,
    vol: float = 1_000_000.0,
    pre_close: float = 10.0,
    ratio: float = 0.10,
    is_st: bool = False,
) -> Bar:
    """Deterministic Bar; limits are derived by the same rules module.

    pre_close defaults to a value that keeps the bar inside the ±10% limit,
    because the engine rejects orders with unknown limit references.
    """
    high = h if h is not None else max(o, c)
    low = l if l is not None else min(o, c)
    rule = type("R", (), {"ratio": ratio, "no_limit": False})()
    limit_up, limit_down = limit_prices(pre_close, rule)
    return Bar(
        date=date,
        symbol=symbol,
        open=o,
        high=high,
        low=low,
        close=c,
        volume=vol,
        pre_close=pre_close,
        limit_up_price=limit_up,
        limit_down_price=limit_down,
        is_st=is_st,
    )


def _target(date: int, weights: dict[str, float]) -> TargetPortfolio:
    return TargetPortfolio(decision_date=date, weights=weights)


def _scenarios() -> dict[str, dict[str, Any]]:
    """Fixed scenarios; every one is deterministic and DB-free."""
    bars_basic = {
        20240102: {SYM: _bar(20240102, o=10.0, c=10.5, pre_close=9.5)},
        20240103: {SYM: _bar(20240103, o=10.5, c=11.0, pre_close=10.5)},
        20240104: {SYM: _bar(20240104, o=11.0, c=11.5, pre_close=11.0)},
    }
    bars_multi = {
        20240102: {
            SYM: _bar(20240102, o=10.0, c=10.5, pre_close=9.5),
            SYM_B: _bar(20240102, SYM_B, o=20.0, c=20.5, pre_close=19.0),
        },
        20240103: {
            SYM: _bar(20240103, o=10.5, c=11.0, pre_close=10.5),
            SYM_B: _bar(20240103, SYM_B, o=20.5, c=21.0, pre_close=20.5),
        },
        20240104: {
            SYM: _bar(20240104, o=11.0, c=11.5, pre_close=11.0),
            SYM_B: _bar(20240104, SYM_B, o=21.0, c=21.5, pre_close=21.0),
        },
    }
    bars_limits = {
        20240102: {SYM: _bar(20240102, o=10.0, c=10.5, pre_close=10.0)},
        20240103: {SYM: _bar(20240103, o=11.0, c=11.0, pre_close=10.0)},  # open at limit-up
    }
    bars_zero_volume = {
        20240102: {SYM: _bar(20240102, o=10.0, c=10.5, pre_close=9.5)},
        20240103: {SYM: _bar(20240103, o=10.5, c=11.0, vol=0.0, pre_close=10.5)},
    }
    bars_st = {
        20240102: {SYM: _bar(20240102, o=10.0, c=10.5, pre_close=9.5)},
        20240103: {SYM: _bar(20240103, o=10.5, c=11.0, is_st=True, pre_close=10.5)},
    }

    return {
        "buy_then_sell_default_costs": dict(
            bars=bars_basic,
            decisions={20240102: _target(20240102, {SYM: 0.01}), 20240103: _target(20240103, {})},
        ),
        "insufficient_cash_reject": dict(
            bars=bars_basic,
            decisions={20240102: _target(20240102, {SYM: 1.0})},
            initial_cash=1_050.0,  # one lot costs slightly more than this: INSUFFICIENT_CASH
        ),
        "limit_up_reject": dict(
            bars=bars_limits,
            decisions={20240102: _target(20240102, {SYM: 0.01})},
        ),
        "zero_volume_reject": dict(
            bars=bars_zero_volume,
            decisions={20240102: _target(20240102, {SYM: 0.01})},
        ),
        "multi_symbol_rebalance": dict(
            bars=bars_multi,
            decisions={
                20240102: _target(20240102, {SYM: 0.02, SYM_B: 0.01}),
                20240103: _target(20240103, {SYM: 0.0, SYM_B: 0.03}),
            },
        ),
        "st_filter_reject": dict(
            bars=bars_st,
            decisions={20240102: _target(20240102, {SYM: 0.01})},
            rules=RuleSet(enable_st_filter=True),
        ),
    }


def _num(value: Any) -> Any:
    if isinstance(value, (float, Decimal)):
        return str(value)
    return value


def _walk(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _walk(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_walk(v) for v in value]
    return _num(value)


def _project(result: Any) -> dict[str, Any]:
    """Stable projection of a BacktestResult, independent of field types."""
    return {
        "orders": [
            {
                "date": o.date,
                "symbol": o.symbol,
                "side": o.side,
                "requested_shares": o.requested_shares,
                "filled_shares": o.filled_shares,
                "status": o.status,
                "reason": o.reason,
                "trigger_price": _num(o.trigger_price),
            }
            for o in result.orders
        ],
        "fills": [
            {
                "date": f.date,
                "symbol": f.symbol,
                "side": f.side,
                "shares": f.shares,
                "price": _num(f.price),
                "commission": _num(f.commission),
                "stamp_duty": _num(f.stamp_duty),
                "transfer_fee": _num(f.transfer_fee),
                "slippage": _num(f.slippage),
                "total_cost": _num(f.total_cost),
                "net_cash": _num(f.net_cash),
            }
            for f in result.fills
        ],
        "ledger": [
            {
                "date": e.date,
                "kind": e.kind,
                "symbol": e.symbol,
                "shares": e.shares,
                "cash_delta": _num(e.cash_delta),
            }
            for e in result.ledger
        ],
        "positions": [
            {
                "date": p.date,
                "symbol": p.symbol,
                "shares": p.shares,
                "avg_cost": _num(p.avg_cost),
                "last_price": _num(p.last_price),
                "market_value": _num(p.market_value),
            }
            for p in result.positions
        ],
        "equity_curve": [
            {
                "date": p.date,
                "cash": _num(p.cash),
                "market_value": _num(p.market_value),
                "total_asset": _num(p.total_asset),
                "nav": _num(p.nav),
                "cumulative_return": _num(p.cumulative_return),
            }
            for p in result.equity_curve
        ],
        "trades": [
            {
                "trade_id": t.trade_id,
                "symbol": t.symbol,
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
            }
            for t in result.trades
        ],
        "costs": {
            "commission": _num(result.costs.commission),
            "stamp_duty": _num(result.costs.stamp_duty),
            "transfer_fee": _num(result.costs.transfer_fee),
            "slippage": _num(result.costs.slippage),
            "total": _num(result.costs.total),
        },
        "metrics": {k: _num(v) for k, v in result.metrics.items()},
        "deviations": [
            {
                "date": d.date,
                "symbol": d.symbol,
                "target_weight": _num(d.target_weight),
                "target_shares": d.target_shares,
                "filled_shares": d.filled_shares,
                "reason": d.reason,
            }
            for d in result.deviations
        ],
        "exit_events": [
            {
                "exit_event_id": e.exit_event_id,
                "trade_id": e.trade_id,
                "decision_date": e.decision_date,
                "reason": e.reason,
                "reference_price": _num(e.reference_price),
                "stop_price": _num(e.stop_price),
                "take_price": _num(e.take_price),
                "status": e.status,
            }
            for e in result.exit_events
        ],
    }


def build_snapshot() -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for name, spec in _scenarios().items():
        result = run_backtest(
            spec["bars"],
            spec["decisions"],
            initial_cash=spec.get("initial_cash", 1_000_000.0),
            run_id=f"snapshot-{name}",
            rules=spec.get("rules", RuleSet()),
        )
        snapshot[name] = _project(result)
    return snapshot


def _leaves(value: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        out: list[tuple[str, Any]] = []
        for key in sorted(value):
            out.extend(_leaves(value[key], f"{path}.{key}" if path else str(key)))
        return out
    if isinstance(value, list):
        out = []
        for index, item in enumerate(value):
            out.extend(_leaves(item, f"{path}[{index}]"))
        return out
    return [(path, value)]


def _normalize(value: Any) -> tuple[str, Any]:
    """Return (kind, normalized) where numeric strings are q6-normalized."""
    if isinstance(value, str):
        try:
            return ("num", Decimal(value).quantize(Q6, rounding=ROUND_HALF_UP))
        except (InvalidOperation, ValueError):
            return ("str", value)
    if isinstance(value, bool) or value is None:
        return ("raw", value)
    if isinstance(value, int):
        return ("num", Decimal(value).quantize(Q6, rounding=ROUND_HALF_UP))
    return ("raw", value)


def compare_snapshots(pre: dict, post: dict) -> dict[str, Any]:
    """Field-by-field comparison after q6 normalization."""
    pre_leaves = dict(_leaves(pre))
    post_leaves = dict(_leaves(post))
    paths = sorted(set(pre_leaves) | set(post_leaves))
    equal = 0
    diffs: list[dict[str, Any]] = []
    for path in paths:
        if path not in pre_leaves or path not in post_leaves:
            diffs.append({"path": path, "pre": pre_leaves.get(path, "<missing>"),
                          "post": post_leaves.get(path, "<missing>"),
                          "reason": "field presence changed"})
            continue
        pre_kind, pre_norm = _normalize(pre_leaves[path])
        post_kind, post_norm = _normalize(post_leaves[path])
        if pre_kind == post_kind == "num" and pre_norm == post_norm:
            equal += 1
        elif pre_kind == post_kind and pre_norm == post_norm:
            equal += 1
        else:
            diffs.append({
                "path": path,
                "pre": pre_leaves[path],
                "post": post_leaves[path],
                "pre_q6": str(pre_norm) if pre_kind == "num" else pre_norm,
                "post_q6": str(post_norm) if post_kind == "num" else post_norm,
            })
    return {
        "compared": len(paths),
        "equal": equal,
        "diff_count": len(diffs),
        "diffs": diffs,
    }


def dump(path: str) -> None:
    Path(path).write_text(json.dumps(build_snapshot(), indent=2, sort_keys=True))


def load(path: str) -> dict:
    return json.loads(Path(path).read_text())


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "dump":
        dump(argv[2])
        print(f"snapshot written to {argv[2]}")
        return 0
    if len(argv) >= 4 and argv[1] == "compare":
        report = compare_snapshots(load(argv[2]), load(argv[3]))
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["diff_count"] == 0 else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
