"""G7.0 — independent Decimal reference model and golden tests.

This module deliberately does NOT import ``accounting.money``, ``CostModel`` or
``Portfolio``. It is the independent oracle required before the canonical
kernel's float arithmetic is migrated: the production path is compared against
this model, not against another production implementation.

Decimal authority boundary exercised here:

  * execution price, slippage, commission, stamp duty, transfer fee, cash,
    cost basis, realized PnL, equity and NAV are Decimal;
  * share counts and dates are integers;
  * research-only values (ZScore/feature/score) are outside this model.

The current kernel still computes internally in float. The comparison test
records the observed difference at the persistence boundary; G7.1-G7.4 may only
change production once this oracle and its golden values are stable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_LISTING,
    B0_START,
    build_dual_series_fixture,
)
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

Q6 = Decimal("0.000001")
BP = Decimal("0.0001")
INITIAL_CASH = Decimal("100000")
SHARES = 100
JAN02 = 20240102
JAN03 = 20240103
JAN05 = 20240105
JAN08 = 20240108
LISTING_ID = str(B0_LISTING)


def q6(value: Decimal) -> Decimal:
    return value.quantize(Q6, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class DecimalFill:
    date: int
    side: str
    raw_price: Decimal
    shares: int
    price: Decimal
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    slippage: Decimal
    net_cash: Decimal


class DecimalCosts:
    """Independent implementation of the documented A-share cost formulas."""

    def __init__(
        self,
        *,
        commission_bp: Decimal = Decimal("2.5"),
        stamp_bp: Decimal = Decimal("5"),
        slippage_bp: Decimal = Decimal("5"),
        transfer_bp: Decimal = Decimal("0"),
    ) -> None:
        self.commission_bp = commission_bp
        self.stamp_bp = stamp_bp
        self.slippage_bp = slippage_bp
        self.transfer_bp = transfer_bp

    def fill(self, date: int, side: str, raw_price: Decimal, shares: int) -> DecimalFill:
        if side == "BUY":
            price = q6(raw_price * (1 + self.slippage_bp * BP))
        else:
            price = q6(raw_price * (1 - self.slippage_bp * BP))
        gross = price * shares
        commission = q6(gross * self.commission_bp * BP)
        stamp = q6(gross * self.stamp_bp * BP) if side == "SELL" else Decimal("0")
        transfer = q6(gross * self.transfer_bp * BP)
        slippage = q6(abs(price - raw_price) * shares)
        fees = commission + stamp + transfer
        net_cash = -(gross + fees) if side == "BUY" else gross - fees
        return DecimalFill(
            date,
            side,
            raw_price,
            shares,
            price,
            commission,
            stamp,
            transfer,
            slippage,
            net_cash,
        )


class DecimalLedger:
    """Single-listing Decimal ledger: cash, cost basis, realized PnL."""

    def __init__(self, costs: DecimalCosts, initial_cash: Decimal) -> None:
        self.costs = costs
        self.cash = initial_cash
        self.initial_cash = initial_cash
        self.shares = 0
        self.cost_basis = Decimal("0")
        self.realized_pnl = Decimal("0")
        self.fills: list[DecimalFill] = []

    @property
    def avg_cost(self) -> Decimal:
        return self.cost_basis / self.shares if self.shares else Decimal("0")

    def apply(self, date: int, side: str, raw_price: Decimal, shares: int) -> DecimalFill:
        fill = self.costs.fill(date, side, raw_price, shares)
        self.fills.append(fill)
        self.cash += fill.net_cash
        if side == "BUY":
            self.cost_basis += -fill.net_cash
            self.shares += shares
        else:
            if shares > self.shares:
                raise ValueError("oracle cannot sell more than held")
            removed = self.avg_cost * shares
            proceeds = fill.net_cash
            self.realized_pnl += proceeds - removed
            self.cost_basis -= removed
            self.shares -= shares
            if self.shares == 0:
                self.cost_basis = Decimal("0")
        return fill

    def equity(self, mark: Decimal) -> Decimal:
        return self.cash + mark * self.shares


def _run_production() -> tuple[object, object, object]:
    dual = build_dual_series_fixture()
    config = KernelExecutionConfig(
        allocation=FixedSharesAllocation(SHARES),
        cost_model=CostModel(
            commission_bp=2.5, stamp_bp=5.0, slippage_bp=5.0, transfer_bp=0.0
        ),
        listing_identities={
            LISTING_ID: ListingIdentity(
                listing_id=LISTING_ID, exchange="sh", symbol_code="688001"
            )
        },
    )
    runner = FixtureCanonicalPortfolioRunner(
        clock=dual.research_clock(),
        universe=Universe.of([LISTING_ID]),
        initial_cash=INITIAL_CASH,
        backtest_run_id="bt-g7-oracle",
        config=config,
        raw_execution_clock=dual.execution_clock(),
    )
    dataset = SignalDataset.of(
        [
            Signal("srun-g7-oracle", LISTING_ID, date(2024, 1, 2), SignalAction.ENTRY),
            Signal("srun-g7-oracle", LISTING_ID, date(2024, 1, 5), SignalAction.EXIT),
        ],
        strategy_run_id="srun-g7-oracle",
    )
    manifest = runner.run(dataset, B0_START, B0_END)
    return runner, manifest, dataset


# --- golden values ---------------------------------------------------------


def test_buy_fill_golden_values() -> None:
    fill = DecimalCosts().fill(JAN03, "BUY", Decimal("11"), SHARES)
    assert fill.price == Decimal("11.005500")
    assert fill.commission == Decimal("0.275138")
    assert fill.stamp_duty == Decimal("0")
    assert fill.transfer_fee == Decimal("0")
    assert fill.slippage == Decimal("0.550000")
    assert fill.net_cash == Decimal("-1100.825138")


def test_sell_fill_golden_values() -> None:
    fill = DecimalCosts().fill(JAN08, "SELL", Decimal("14"), SHARES)
    assert fill.price == Decimal("13.993000")
    assert fill.commission == Decimal("0.349825")
    assert fill.stamp_duty == Decimal("0.699650")
    assert fill.transfer_fee == Decimal("0")
    assert fill.slippage == Decimal("0.700000")
    assert fill.net_cash == Decimal("1398.250525")


def test_round_trip_cash_and_pnl_are_conserved() -> None:
    ledger = DecimalLedger(DecimalCosts(), INITIAL_CASH)
    buy = ledger.apply(JAN03, "BUY", Decimal("11"), SHARES)
    sell = ledger.apply(JAN08, "SELL", Decimal("14"), SHARES)

    assert ledger.shares == 0
    assert ledger.cost_basis == 0
    assert ledger.cash == INITIAL_CASH - (-buy.net_cash) + sell.net_cash
    assert ledger.cash == Decimal("100297.425387")
    assert ledger.realized_pnl == sell.net_cash - (-buy.net_cash)
    assert ledger.equity(Decimal("14")) == ledger.cash


def test_nav_is_equity_over_initial_cash() -> None:
    ledger = DecimalLedger(DecimalCosts(), INITIAL_CASH)
    ledger.apply(JAN03, "BUY", Decimal("11"), SHARES)
    # JAN03 Raw close is 11 in the fixture; marking at Raw close must equal
    # cash + 100 * 11, not an HFQ price or a cost-basis fallback.
    equity = ledger.equity(Decimal("11"))
    assert equity == ledger.cash + Decimal("1100")
    assert equity / INITIAL_CASH == Decimal("0.99999174862")


# --- comparison against the current canonical kernel ----------------------


def test_current_float_kernel_matches_the_decimal_oracle() -> None:
    runner, manifest, dataset = _run_production()
    result = runner.result
    assert result is not None
    assert dataset.row_count == 2

    oracle = DecimalLedger(DecimalCosts(), INITIAL_CASH)
    oracle.apply(JAN03, "BUY", Decimal("11"), SHARES)
    oracle.apply(JAN08, "SELL", Decimal("14"), SHARES)

    assert manifest.final_cash is not None
    assert manifest.final_equity is not None
    prod_cash = Decimal(str(manifest.final_cash))
    prod_equity = Decimal(str(manifest.final_equity))
    assert abs(prod_cash - oracle.cash) <= Decimal("0.000001"), (
        f"cash difference: production={prod_cash} oracle={oracle.cash}"
    )
    assert abs(prod_equity - oracle.cash) <= Decimal("0.000001"), (
        f"equity difference: production={prod_equity} oracle={oracle.cash}"
    )

    assert len(result.fills) == len(oracle.fills) == 2
    for prod_fill, decimal_fill in zip(result.fills, oracle.fills, strict=True):
        assert Decimal(str(prod_fill.price)) == decimal_fill.price
        assert Decimal(str(prod_fill.commission)) == decimal_fill.commission
        assert Decimal(str(prod_fill.stamp_duty)) == decimal_fill.stamp_duty
        assert Decimal(str(prod_fill.transfer_fee)) == decimal_fill.transfer_fee
        assert Decimal(str(prod_fill.slippage)) == decimal_fill.slippage


# --- G7.1 Decimal cost/rule/action primitives -----------------------------


from nooshare_core.backtest.domain.rules import LimitRule, limit_prices_decimal  # noqa: E402
from nooshare_core.backtest.historical_runtime.corporate_actions import (  # noqa: E402
    reference_price_on_ex_date_decimal,
)


def test_decimal_cost_model_matches_the_oracle() -> None:
    production = CostModel(commission_bp=2.5, stamp_bp=5.0, slippage_bp=5.0)
    oracle = DecimalCosts()
    for side, raw in (("BUY", Decimal("11")), ("SELL", Decimal("14"))):
        expected = oracle.fill(JAN03 if side == "BUY" else JAN08, side, raw, SHARES)
        got = production.breakdown_decimal(raw, SHARES, side)
        assert got == {
            "price": expected.price,
            "commission": expected.commission,
            "stamp_duty": expected.stamp_duty,
            "transfer_fee": expected.transfer_fee,
            "slippage": expected.slippage,
        }


def test_decimal_limit_prices_round_half_up_at_two_decimals() -> None:
    rule = LimitRule(ratio=0.10, no_limit=False, source="test")
    assert limit_prices_decimal(Decimal("10"), rule) == (
        Decimal("11.00"),
        Decimal("9.00"),
    )
    # 10.005 * 1.1 = 11.0055 -> 11.01 (half-up), not banker's 11.00/11.01 drift.
    assert limit_prices_decimal(Decimal("10.005"), rule) == (
        Decimal("11.01"),
        Decimal("9.00"),
    )
    no_limit = LimitRule(ratio=0.0, no_limit=True, source="test")
    assert limit_prices_decimal(Decimal("10"), no_limit) == (None, None)


def test_decimal_ex_date_reference_matches_the_float_api() -> None:
    from datetime import date

    from nooshare_core.backtest.domain.corporate_actions import (
        BONUS_AND_CAPITALIZATION,
        CASH_DIVIDEND,
        CorporateActionEvent,
        RIGHTS_ISSUE,
    )
    from nooshare_core.backtest.historical_runtime.corporate_actions import (
        reference_price_on_ex_date,
    )

    events = [
        CorporateActionEvent("x", date(2024, 1, 4), CASH_DIVIDEND, cash_per_share=0.5),
        CorporateActionEvent(
            "x", date(2024, 1, 4), BONUS_AND_CAPITALIZATION, shares_per_share=0.1
        ),
        CorporateActionEvent(
            "x", date(2024, 1, 4), RIGHTS_ISSUE,
            shares_per_share=0.2, rights_price=5.0,
        ),
    ]
    assert reference_price_on_ex_date_decimal(Decimal("10"), events) == Decimal("8.08")
    assert reference_price_on_ex_date(10.0, events) == pytest.approx(8.08)
