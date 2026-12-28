"""G7.2 — the portfolio/ledger boundary is Decimal, not binary float.

These tests use Decimal inputs directly (the kernel's Fill/Bar event models are
still float until G7.3/G7.4) and assert exact running balances. A float ledger
would fail the repeated partial-fill case because every fill would round into a
binary representation before the next addition.
"""

from __future__ import annotations

from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import q6
from nooshare_core.backtest.domain.models import Bar, Fill, TargetPortfolio
from nooshare_core.backtest.execution.execution import ExecutionConfig, plan_orders

COSTS = CostModel()
INITIAL_CASH = Decimal("100000")


def _fill(day: int, side: str, shares: int, price: Decimal) -> Fill:
    bd = COSTS.breakdown_decimal(price, shares, side)
    return Fill(
        date=day,
        symbol="AAA",
        side=side,
        shares=shares,
        price=bd["price"],
        commission=bd["commission"],
        stamp_duty=bd["stamp_duty"],
        transfer_fee=bd["transfer_fee"],
        slippage=bd["slippage"],
    )


def _bar(day: int, price: Decimal) -> Bar:
    return Bar(
        date=day,
        symbol="AAA",
        open=price,
        high=price,
        low=price,
        close=price,
        mark_price=price,
        volume=1000,
    )


def test_cash_and_ledger_keep_exact_decimal_balances() -> None:
    portfolio = Portfolio(cash=INITIAL_CASH)
    buys = [
        _fill(20240102, "BUY", 1234, Decimal("10.01")),
        _fill(20240103, "BUY", 777, Decimal("10.07")),
    ]
    for fill in buys:
        portfolio.apply_fill(fill)

    expected_cash = INITIAL_CASH + sum((f.net_cash for f in buys), Decimal("0"))
    assert isinstance(portfolio.cash, Decimal)
    assert portfolio.cash == expected_cash
    assert [entry.cash_delta for entry in portfolio.ledger] == [
        q6(f.net_cash) for f in buys
    ]
    assert all(isinstance(entry.cash_delta, Decimal) for entry in portfolio.ledger)

    sell = _fill(20240104, "SELL", 1500, Decimal("10.13"))
    portfolio.apply_fill(sell)
    assert portfolio.cash == expected_cash + sell.net_cash
    assert portfolio.ledger[-1].cash_delta == q6(sell.net_cash)


def test_mark_and_planner_consume_decimal_inputs_without_float_drift() -> None:
    portfolio = Portfolio(cash=INITIAL_CASH)
    fill = _fill(20240102, "BUY", 1000, Decimal("10.01"))
    portfolio.apply_fill(fill)

    point, snapshots = portfolio.mark(
        20240103, {"AAA": _bar(20240103, Decimal("10.5"))}, INITIAL_CASH
    )
    assert point.cash == q6(portfolio.cash)
    assert snapshots[0].market_value == q6(Decimal("10500"))
    assert point.total_asset == q6(portfolio.cash + Decimal("10500"))
    assert point.nav == q6(point.total_asset / INITIAL_CASH)
    assert all(
        isinstance(value, Decimal)
        for value in (point.cash, point.market_value, point.total_asset, point.nav)
    )

    orders = plan_orders(
        TargetPortfolio(decision_date=20240102, weights={"AAA": Decimal("0.5")}),
        Portfolio(cash=INITIAL_CASH),
        {"AAA": _bar(20240103, Decimal("7.77"))},
        INITIAL_CASH,
        ExecutionConfig(),
    )
    # 100000 * 0.5 / 7.77 = 6435.0... -> A-share lot rounding to 6400.
    assert len(orders) == 1
    assert orders[0].requested_shares == 6400


def test_result_json_round_trip_preserves_decimal_accounting() -> None:
    from nooshare_core.backtest.domain.models import EquityPoint, result_from_dict

    payload = {
        "metadata": {
            "run_id": "decimal-roundtrip",
            "engine_version": "test",
            "config": {},
        },
        "schema_version": 2,
        "equity_curve": [
            {
                "date": 20240102,
                "cash": "99999.123456",
                "market_value": "0.876544",
                "total_asset": "100000.000000",
                "nav": "1.000000",
                "cumulative_return": "0.000000",
            }
        ],
    }
    result = result_from_dict(payload)
    point = result.equity_curve[0]
    assert isinstance(point, EquityPoint)
    assert point.cash == Decimal("99999.123456")
    assert point.total_asset == Decimal("100000.000000")
    assert isinstance(result.to_dict()["equity_curve"][0]["cash"], str)
