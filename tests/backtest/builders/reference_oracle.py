"""Hand-computation oracle for B1 (test asset only).

Pure stdlib: no ``nooshare_core.backtest.*`` import, no production enum, no runtime
state. Every function maps fixed numeric inputs to a Decimal expectation that
can be checked by hand. This is the correctness target for the later
float->Decimal migration and stage-2 differential tests, not a reimplementation
of any production module.

Formula authority: ``implementation-docs/nooshare-backtest/execution-model.md``
(cost formulas, moving-average position cost, Raw-close mark, order status and
T+1). Money/price values are quantized to 6 decimals with ROUND_HALF_UP, the
precision used by the current ``costs.py`` breakdown; the design doc does not
state an exponent explicitly, so this is recorded here as the chosen target.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

BP = Decimal("0.0001")
MONEY_QUANT = Decimal("0.000001")
ZERO = Decimal("0")

# Rejection / skip reason vocabulary from execution-model.md.
BUY_REJECT_REASONS = (
    "OPEN_LIMIT_UP",
    "OPEN_LIMIT_DOWN",
    "SUSPENDED",
    "NO_MARKET_DATA",
    "ST",
    "LISTING_NOT_STARTED",
)
SELL_SKIP_REASONS = ("NO_SELLABLE_POSITION", "T_PLUS_1")


@dataclass(frozen=True)
class CostParams:
    """Cost rates in basis points; defaults match execution-model.md."""

    commission_bp: Decimal = Decimal("2.5")
    stamp_bp: Decimal = Decimal("5")
    slippage_bp: Decimal = Decimal("5")
    transfer_bp: Decimal = Decimal("0")


DEFAULT_COSTS = CostParams()

# A zero-cost configuration keeps the legacy P0 hand scenario expressible
# without importing any production cost model.
ZERO_COSTS = CostParams(
    commission_bp=ZERO, stamp_bp=ZERO, slippage_bp=ZERO, transfer_bp=ZERO
)


def q(value: Decimal) -> Decimal:
    """Quantize to the oracle's money precision, ROUND_HALF_UP."""
    return Decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class FillExpectation:
    """Per-fill hand-computed value; all money fields are quantized."""

    side: Literal["BUY", "SELL"]
    shares: int
    raw_price: Decimal
    slippage_price: Decimal
    gross_at_slippage: Decimal
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    slippage_amount: Decimal
    cash_delta: Decimal
    trade_date: date


@dataclass(frozen=True)
class PositionExpectation:
    """Position state after applying fills."""

    shares: int
    average_cost: Decimal
    realized_pnl: Decimal = ZERO


@dataclass(frozen=True)
class OrderExpectation:
    """Order with no actual fill: no cash and no position change."""

    status: str
    reason: str
    filled_shares: int
    cash_delta: Decimal


@dataclass(frozen=True)
class MarkExpectation:
    """Mark-to-market identity: cash + Raw close value = equity."""

    cash: Decimal
    market_value: Decimal
    equity: Decimal
    net_value: Decimal


# --- 1/2. Fill and cost breakdown ----------------------------------------


def _fill(
    side: Literal["BUY", "SELL"],
    raw_price: Decimal,
    shares: int,
    trade_date: date,
    costs: CostParams,
) -> FillExpectation:
    raw = Decimal(raw_price)
    if shares <= 0:
        raise ValueError("shares must be positive")
    slip_factor = Decimal("1") + (
        costs.slippage_bp * BP if side == "BUY" else -costs.slippage_bp * BP
    )
    slip_price = q(raw * slip_factor)
    gross = q(slip_price * shares)
    commission = q(gross * costs.commission_bp * BP)
    stamp = q(gross * costs.stamp_bp * BP) if side == "SELL" else ZERO
    transfer = q(gross * costs.transfer_bp * BP)
    slippage_amount = q(abs(slip_price - raw) * shares)
    fees = commission + stamp + transfer
    cash_delta = -(gross + fees) if side == "BUY" else gross - fees
    return FillExpectation(
        side=side,
        shares=shares,
        raw_price=raw,
        slippage_price=slip_price,
        gross_at_slippage=gross,
        commission=commission,
        stamp_duty=stamp,
        transfer_fee=transfer,
        slippage_amount=slippage_amount,
        cash_delta=q(cash_delta),
        trade_date=trade_date,
    )


def buy_fill(
    raw_price: Decimal,
    shares: int,
    trade_date: date,
    costs: CostParams = DEFAULT_COSTS,
) -> FillExpectation:
    """①买入成交 + ②买入费用：等效价 = raw*(1+slip)*(1+comm)."""
    return _fill("BUY", raw_price, shares, trade_date, costs)


def sell_fill(
    raw_price: Decimal,
    shares: int,
    trade_date: date,
    costs: CostParams = DEFAULT_COSTS,
) -> FillExpectation:
    """⑤卖出成交 + ②卖出费用：等效价 = raw*(1-slip)*(1-(comm+stamp))."""
    return _fill("SELL", raw_price, shares, trade_date, costs)


def fee_breakdown(fill: FillExpectation) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """②显式费用拆分：佣金、印花税、过户费、滑点金额。"""
    return (
        fill.commission,
        fill.stamp_duty,
        fill.transfer_fee,
        fill.slippage_amount,
    )


# --- 3/5. Position lots and realized PnL --------------------------------


def apply_buy(
    before: PositionExpectation, fill: FillExpectation
) -> PositionExpectation:
    """③持仓批次：移动加权平均，新批次成本为买入实际付现。"""
    if fill.side != "BUY":
        raise ValueError("apply_buy expects a BUY fill")
    invested = -fill.cash_delta
    new_shares = before.shares + fill.shares
    if new_shares <= 0:
        raise ValueError("position shares must be positive after a buy")
    total_cost = before.average_cost * before.shares + invested
    return PositionExpectation(
        shares=new_shares,
        average_cost=q(total_cost / new_shares),
        realized_pnl=before.realized_pnl,
    )


def t_plus_1_allows_sell(bought_date: date, exec_date: date) -> bool:
    """④T+1：买入批次日必须严格早于卖出执行日。"""
    return bought_date < exec_date


def apply_sell(
    before: PositionExpectation, fill: FillExpectation
) -> tuple[PositionExpectation, Decimal]:
    """⑤卖出结转：已实现盈亏 = (滑点卖价 - 平均成本)*股数 - 显式费用。"""
    if fill.side != "SELL":
        raise ValueError("apply_sell expects a SELL fill")
    if before.shares < fill.shares:
        raise ValueError("cannot sell more shares than held")
    fees = fill.commission + fill.stamp_duty + fill.transfer_fee
    realized = q((fill.slippage_price - before.average_cost) * fill.shares - fees)
    after = PositionExpectation(
        shares=before.shares - fill.shares,
        average_cost=before.average_cost if before.shares > fill.shares else ZERO,
        realized_pnl=q(before.realized_pnl + realized),
    )
    return after, realized


# --- 6/7. Rejection and cancellation ------------------------------------


def reject_order(reason: str, requested_shares: int) -> OrderExpectation:
    """⑥拒单：REJECTED（条件不符）或 SKIPPED（无可成交对象），零副作用。"""
    status = "SKIPPED" if reason in SELL_SKIP_REASONS else "REJECTED"
    return OrderExpectation(
        status=status, reason=reason, filled_shares=0, cash_delta=ZERO
    )


def cancel_order(reason: str = "USER_REQUEST") -> OrderExpectation:
    """⑦撤单：CANCELLED，无实际 Fill，现金/持仓/已实现盈亏均不变。"""
    return OrderExpectation(
        status="CANCELLED", reason=reason, filled_shares=0, cash_delta=ZERO
    )


# --- 8. Mark to market ---------------------------------------------------


def mark_to_market(
    cash: Decimal,
    holdings: tuple[tuple[int, Decimal], ...],
    initial_cash: Decimal,
) -> MarkExpectation:
    """⑧盯市：市值 = Raw Close × 股数；净值 = (现金+市值)/初始现金。"""
    market_value = sum(
        (q(Decimal(shares) * close) for shares, close in holdings), ZERO
    )
    equity = q(Decimal(cash) + market_value)
    net_value = q(equity / Decimal(initial_cash))
    return MarkExpectation(
        cash=q(cash),
        market_value=q(market_value),
        equity=equity,
        net_value=net_value,
    )
