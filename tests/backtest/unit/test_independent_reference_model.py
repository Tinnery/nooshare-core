"""Zero-import independent oracle: AST guard + eight hand-computable operations."""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path

from tests.backtest.builders.reference_oracle import (
    DEFAULT_COSTS,
    ZERO,
    apply_buy,
    apply_sell,
    buy_fill,
    cancel_order,
    fee_breakdown,
    mark_to_market,
    q,
    reject_order,
    sell_fill,
    t_plus_1_allows_sell,
    PositionExpectation,
)

REPO = Path(__file__).resolve().parents[3]
ORACLE = REPO / "tests" / "backtest" / "builders" / "reference_oracle.py"
PRODUCTION = REPO / "nooshare_core.backtest"
ALLOWED_STDLIB = {"__future__", "dataclasses", "datetime", "decimal", "typing"}


def _import_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                roots.add(node.module.split(".")[0])
    return roots


def test_oracle_imports_are_stdlib_only() -> None:
    """Independence is falsifiable: no production import reaches the oracle."""
    roots = _import_roots(ast.parse(ORACLE.read_text(encoding="utf-8")))
    assert roots <= ALLOWED_STDLIB, roots
    assert not roots & {"nooshare_core.backtest", "nooshare_core.strategy"}, roots


def test_production_never_imports_reference_oracle() -> None:
    """Reverse guard: no production module may reference the test oracle."""
    violations: list[str] = []
    for path in sorted(PRODUCTION.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for root in _import_roots(tree):
            if "reference_oracle" in root:
                violations.append(f"{path.name}: {root}")
        if "reference_oracle" in source:
            violations.append(f"{path.name}: textual reference")
    assert violations == [], violations


def test_01_buy_fill_matches_hand_computed_equivalent_price() -> None:
    """①买入：raw 10 * 100，含 5bp 滑点的等效付现逐字段匹配。"""
    fill = buy_fill(Decimal("10"), 100, date(2024, 1, 3))
    assert fill.side == "BUY"
    assert fill.shares == 100
    assert fill.raw_price == Decimal("10")
    assert fill.slippage_price == Decimal("10.005000")
    assert fill.gross_at_slippage == Decimal("1000.500000")
    assert fill.cash_delta == Decimal("-1000.750125")
    assert fill.trade_date == date(2024, 1, 3)
    # Doc equivalent price: raw*(1+slip)*(1+comm)*shares.
    assert -fill.cash_delta == q(
        Decimal("10") * Decimal("1.0005") * Decimal("1.00025") * 100
    )


def test_02_fee_breakdown_uses_half_up_quantization() -> None:
    """②佣金/印花税/过户费：双边费用分列，ROUND_HALF_UP 可证伪。"""
    buy = buy_fill(Decimal("10"), 100, date(2024, 1, 3))
    sell = sell_fill(Decimal("12"), 100, date(2024, 1, 5))
    assert fee_breakdown(buy) == (
        Decimal("0.250125"),
        Decimal("0"),
        Decimal("0.000000"),
        Decimal("0.500000"),
    )
    assert fee_breakdown(sell) == (
        Decimal("0.299850"),
        Decimal("0.599700"),
        Decimal("0.000000"),
        Decimal("0.600000"),
    )
    assert q(Decimal("2.0000005")) == Decimal("2.000001")
    assert q(Decimal("2.0000004")) == Decimal("2.000000")


def test_03_position_lot_average_cost_is_weighted() -> None:
    """③持仓批次：两笔买入的移动加权平均成本逐字段匹配。"""
    first = apply_buy(
        PositionExpectation(0, ZERO),
        buy_fill(Decimal("10"), 100, date(2024, 1, 3)),
    )
    assert first == PositionExpectation(100, Decimal("10.007501"), ZERO)
    second = apply_buy(
        first, buy_fill(Decimal("11"), 100, date(2024, 1, 4))
    )
    assert second == PositionExpectation(200, Decimal("10.507876"), ZERO)


def test_04_t_plus_1_requires_strictly_later_execution_day() -> None:
    """④T+1：当日买入当日不可卖，按买入批次日期判断。"""
    bought = date(2024, 1, 2)
    assert t_plus_1_allows_sell(bought, bought) is False
    assert t_plus_1_allows_sell(bought, date(2024, 1, 3)) is True


def test_05_sell_fill_realized_pnl_and_flat_position() -> None:
    """⑤卖出成交与盈亏：滑点卖价减平均成本，扣显式费用。"""
    position = apply_buy(
        PositionExpectation(0, ZERO),
        buy_fill(Decimal("10"), 100, date(2024, 1, 3)),
    )
    fill = sell_fill(Decimal("12"), 100, date(2024, 1, 5))
    after, realized = apply_sell(position, fill)
    assert fill.slippage_price == Decimal("11.994000")
    assert fill.cash_delta == Decimal("1198.500450")
    assert realized == Decimal("197.750350")
    assert after == PositionExpectation(0, ZERO, Decimal("197.750350"))


def test_06_rejection_has_no_fill_and_no_cash_effect() -> None:
    """⑥拒单：REJECTED 与 SKIPPED 均零成交、零现金效应。"""
    rejected = reject_order("OPEN_LIMIT_UP", 100)
    assert rejected.status == "REJECTED"
    assert rejected.reason == "OPEN_LIMIT_UP"
    assert rejected.filled_shares == 0
    assert rejected.cash_delta == ZERO
    skipped = reject_order("T_PLUS_1", 100)
    assert skipped.status == "SKIPPED"
    assert skipped.reason == "T_PLUS_1"
    assert skipped.filled_shares == 0
    assert skipped.cash_delta == ZERO


def test_07_cancellation_has_no_fill_and_no_cash_effect() -> None:
    """⑦撤单：CANCELLED，不建立 Trade，不改变持仓与现金。"""
    cancelled = cancel_order()
    assert cancelled.status == "CANCELLED"
    assert cancelled.reason == "USER_REQUEST"
    assert cancelled.filled_shares == 0
    assert cancelled.cash_delta == ZERO


def test_08_mark_to_market_identity() -> None:
    """⑧盯市：Raw Close × 股数 + cash = equity，净值按初始现金归一。"""
    result = mark_to_market(
        Decimal("100200"), ((100, Decimal("14")),), Decimal("100000")
    )
    assert result.cash == Decimal("100200.000000")
    assert result.market_value == Decimal("1400.000000")
    assert result.equity == Decimal("101600.000000")
    assert result.net_value == Decimal("1.016000")


# -- Metamorphic properties (Gap D) -------------------------------------------

from tests.backtest.builders.reference_oracle import CostParams, ZERO_COSTS


def test_09_metamorphic_same_price_round_trip_is_negative() -> None:
    """Same-price round-trip: realized_pnl < 0 (fees cause loss)."""
    buy = buy_fill(Decimal("10"), 100, date(2024, 1, 3))
    sell = sell_fill(Decimal("10"), 100, date(2024, 1, 5))
    position = apply_buy(PositionExpectation(0, ZERO), buy)
    _, realized = apply_sell(position, sell)
    assert realized < ZERO
    # realized = (sell_slip - avg_cost) * shares - sell_fees
    # With same raw price, sell_slip < avg_cost always (buy slip + fees push avg_cost up)
    expected = q(
        (sell.slippage_price - position.average_cost) * sell.shares
        - (sell.commission + sell.stamp_duty + sell.transfer_fee)
    )
    assert realized == expected


def test_10_metamorphic_multi_security_mark_to_market_additivity() -> None:
    """Multi-security MTM: equity = cash + sum(shares_i * close_i)."""
    cash = Decimal("50000")
    holdings = ((100, Decimal("10")), (200, Decimal("20")), (50, Decimal("100")))
    result = mark_to_market(cash, holdings, Decimal("100000"))
    expected_mv = sum(
        (q(Decimal(s) * c) for s, c in holdings), ZERO
    )
    assert result.market_value == expected_mv
    assert result.equity == q(cash + expected_mv)
    assert result.net_value == q(result.equity / Decimal("100000"))


def test_11_metamorphic_zero_cost_round_trip_preserves_equity() -> None:
    """Zero-cost same-price round-trip: realized = 0, position flat."""
    buy = buy_fill(Decimal("10"), 100, date(2024, 1, 3), ZERO_COSTS)
    sell = sell_fill(Decimal("10"), 100, date(2024, 1, 5), ZERO_COSTS)
    position = apply_buy(PositionExpectation(0, ZERO), buy)
    after, realized = apply_sell(position, sell)
    assert realized == ZERO
    assert after.shares == 0
    assert after.average_cost == ZERO
    assert buy.cash_delta + sell.cash_delta == ZERO


def test_12_metamorphic_higher_fees_never_increase_realized_pnl() -> None:
    """Fee monotonicity: higher rates never increase realized_pnl."""
    low_costs = CostParams(
        commission_bp=Decimal("1"),
        stamp_bp=Decimal("3"),
        slippage_bp=Decimal("2"),
        transfer_bp=ZERO,
    )
    high_costs = CostParams(
        commission_bp=Decimal("5"),
        stamp_bp=Decimal("10"),
        slippage_bp=Decimal("8"),
        transfer_bp=Decimal("1"),
    )
    buy_low = buy_fill(Decimal("10"), 100, date(2024, 1, 3), low_costs)
    sell_low = sell_fill(Decimal("12"), 100, date(2024, 1, 5), low_costs)
    pos_low = apply_buy(PositionExpectation(0, ZERO), buy_low)
    _, realized_low = apply_sell(pos_low, sell_low)

    buy_high = buy_fill(Decimal("10"), 100, date(2024, 1, 3), high_costs)
    sell_high = sell_fill(Decimal("12"), 100, date(2024, 1, 5), high_costs)
    pos_high = apply_buy(PositionExpectation(0, ZERO), buy_high)
    _, realized_high = apply_sell(pos_high, sell_high)

    assert realized_high <= realized_low


def test_13_metamorphic_partial_sell_realized_additivity_within_quant() -> None:
    """Partial sell: avg cost preserved; realized sum within 1 quant of bulk."""
    buy1 = buy_fill(Decimal("10"), 100, date(2024, 1, 3))
    buy2 = buy_fill(Decimal("12"), 100, date(2024, 1, 4))
    pos = apply_buy(PositionExpectation(0, ZERO), buy1)
    pos = apply_buy(pos, buy2)
    assert pos.shares == 200
    avg_cost = pos.average_cost

    sell_partial = sell_fill(Decimal("14"), 50, date(2024, 1, 6))
    after_partial, realized_1 = apply_sell(pos, sell_partial)
    assert after_partial.shares == 150
    assert after_partial.average_cost == avg_cost  # avg cost preserved

    sell_rest = sell_fill(Decimal("14"), 150, date(2024, 1, 7))
    after_rest, realized_2 = apply_sell(after_partial, sell_rest)
    assert after_rest.shares == 0
    assert after_rest.average_cost == ZERO

    sell_all = sell_fill(Decimal("14"), 200, date(2024, 1, 6))
    _, realized_all = apply_sell(pos, sell_all)
    # Partial-sum vs bulk may differ by at most 1 quant due to rounding
    assert abs(q(realized_1 + realized_2) - realized_all) <= Decimal("0.000001")
