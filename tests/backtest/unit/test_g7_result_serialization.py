"""G7.4 — Decimal survives every result and JSON boundary.

The result is a complete event chain, not a single number: orders, fills,
trades, allocations, exits, ledger, positions, equity, deviations and costs.
Each financial field is given a long Decimal value so any float conversion in
serialization or ``result_from_dict`` is observable.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

from nooshare_core.backtest.domain.models import (
    BacktestResult,
    CostSummary,
    EquityPoint,
    ExitEvent,
    Fill,
    LedgerEntry,
    Order,
    PositionSnapshot,
    RunMetadata,
    TargetDeviation,
    Trade,
    TradeFillAllocation,
    result_from_dict,
)

MONEY = Decimal("123456789.123456789")
PRICE = Decimal("10.123456789")
SMALL = Decimal("0.000001")


def _result() -> BacktestResult:
    return BacktestResult(
        metadata=RunMetadata(
            run_id="g7-roundtrip",
            engine_version="test",
            config={"initial_cash": MONEY},
        ),
        orders=[
            Order(
                date=20240103,
                symbol="listing",
                side="BUY",
                requested_shares=100,
                target_weight=0.123456789,
                trigger_price=PRICE,
            )
        ],
        fills=[
            Fill(
                date=20240103,
                symbol="listing",
                side="BUY",
                shares=100,
                price=PRICE,
                commission=SMALL,
                stamp_duty=Decimal("0"),
                transfer_fee=SMALL,
                slippage=MONEY,
            )
        ],
        trades=[
            Trade(
                trade_id="trade",
                symbol="listing",
                avg_entry_price=PRICE,
                avg_exit_price=PRICE,
                gross_pnl=-MONEY,
                net_pnl=-MONEY,
                gross_return=-PRICE,
                net_return=-PRICE,
                total_cost=SMALL,
            )
        ],
        trade_fill_allocations=[
            TradeFillAllocation("trade", "fill", "ENTRY", 100)
        ],
        exit_events=[
            ExitEvent(
                exit_event_id="exit",
                trade_id="trade",
                decision_date=20240103,
                reason="STOP_LOSS",
                reference_price=PRICE,
                stop_price=PRICE,
                take_price=PRICE,
                status="complete",
                timestamp=datetime(2024, 1, 3, 9, 31),
            )
        ],
        ledger=[
            LedgerEntry(
                date=20240103,
                kind="BUY",
                symbol="listing",
                shares=100,
                cash_delta=-MONEY,
                note="px=10.123456789",
            )
        ],
        positions=[
            PositionSnapshot(
                date=20240103,
                symbol="listing",
                shares=100,
                avg_cost=PRICE,
                last_price=PRICE,
                market_value=MONEY,
            )
        ],
        equity_curve=[
            EquityPoint(
                date=20240103,
                cash=-MONEY,
                market_value=MONEY,
                total_asset=SMALL,
                nav=PRICE,
                cumulative_return=-PRICE,
            )
        ],
        costs=CostSummary(
            commission=SMALL,
            stamp_duty=SMALL,
            transfer_fee=SMALL,
            slippage=SMALL,
        ),
        deviations=[
            TargetDeviation(
                date=20240103,
                symbol="listing",
                target_weight=0.123456789,
                target_shares=100,
                filled_shares=100,
                reason="PARTIAL",
            )
        ],
    )


def _decimal_values(result: BacktestResult) -> dict[str, object]:
    return {
        "fill.price": result.fills[0].price,
        "fill.commission": result.fills[0].commission,
        "fill.net_cash": result.fills[0].net_cash,
        "trade.net_pnl": result.trades[0].net_pnl,
        "trade.gross_return": result.trades[0].gross_return,
        "exit.reference_price": result.exit_events[0].reference_price,
        "ledger.cash_delta": result.ledger[0].cash_delta,
        "position.market_value": result.positions[0].market_value,
        "equity.total_asset": result.equity_curve[0].total_asset,
        "equity.nav": result.equity_curve[0].nav,
        "costs.commission": result.costs.commission,
        "order.trigger_price": result.orders[0].trigger_price,
    }


def test_full_result_round_trip_preserves_decimal_types_and_values() -> None:
    result = _result()
    payload = json.dumps(result.to_dict(), sort_keys=True)
    restored = result_from_dict(json.loads(payload))

    assert _decimal_values(restored) == _decimal_values(result)
    for value in _decimal_values(restored).values():
        assert isinstance(value, Decimal), value
    assert isinstance(restored.metadata.config["initial_cash"], str) or isinstance(
        restored.metadata.config["initial_cash"], Decimal
    )


def test_legacy_float_json_is_read_as_decimal_not_float() -> None:
    payload = {
        "metadata": {
            "run_id": "legacy-float",
            "engine_version": "test",
            "config": {"initial_cash": 100000.0},
        },
        "schema_version": 2,
        "fills": [
            {
                "date": 20240103,
                "symbol": "listing",
                "side": "BUY",
                "shares": 100,
                "price": 10.1,
                "commission": 0.1,
                "stamp_duty": 0.0,
                "transfer_fee": 0.0,
                "slippage": 0.1,
            }
        ],
    }
    restored = result_from_dict(payload)
    fill = restored.fills[0]
    assert isinstance(fill.price, Decimal)
    assert fill.price == Decimal("10.1")
    assert fill.net_cash == Decimal("-1010.1")


def test_decimal_serialization_is_exact_at_the_boundary() -> None:
    result = _result()
    payload = result.to_dict()
    assert payload["fills"][0]["price"] == str(PRICE)
    assert payload["equity_curve"][0]["total_asset"] == str(SMALL)
    assert payload["costs"]["commission"] == str(SMALL)
    # No Decimal is left for json.dumps to stringify implicitly.
    encoded = json.dumps(payload, sort_keys=True)
    decoded = json.loads(encoded)
    assert Decimal(decoded["fills"][0]["price"]) == PRICE
