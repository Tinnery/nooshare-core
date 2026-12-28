"""LEGACY minimal portfolio executor: Signal -> Order -> Fill at next day's open.

**Status: Legacy, frozen (B1 (b)).** This module and ``historical_runtime.ledger``
are the P0 minimal execution path. They are NOT the canonical execution kernel
and must not gain new execution, cost or accounting semantics. The canonical
path is ``execution.engine`` / ``execution.kernel`` reached through
``historical_runtime.kernel_execution.CanonicalPortfolioRunner``.

The legacy path is kept for one reason: it is the reference implementation used
by differential tests that prove the canonical adapter preserves P0 semantics
when costs are zero and the allocation policy is ``FixedSharesAllocation(100)``.
Once every consumer has moved to the canonical kernel, this module and the
legacy ledger are deleted — not extended.

Execution model (p0-scratch-design §1.3, §3.6 — deliberately minimal):
  - Fixed 100 shares per trade.
  - A signal decided on day D fills at the OPEN of the next trading day (the
    caller passes that next-day bar; this module never looks at day D's close to
    fill, which would be lookahead).
  - Zero commission, no slippage, no price-limit / T+1 checks.
  - ENTRY -> BUY (rejected if cash insufficient); EXIT -> SELL (rejected if the
    position is smaller than the fixed lot); HOLD -> no-op.

This is NOT a real order-matching engine and must never be described as one.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from nooshare_core.backtest.historical_runtime.ledger import PortfolioLedger
from nooshare_core.backtest.historical_runtime.models import (
    Bar,
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    Signal,
    SignalAction,
)

FIXED_LOT_QUANTITY = 100

# Disclosure recorded in every manifest produced through this legacy path, so a
# reader can never mistake a zero-fee fixed-lot number for a canonical result.
LEGACY_EXECUTION_ENGINE = "legacy-minimal-fixed-lot"
LEGACY_FILL_POLICY = (
    "next official trading day Raw open; fixed 100 shares; zero fees; "
    "no T+1, no price-limit or suspension rules"
)
LEGACY_EXECUTION_SEMANTICS: dict[str, object] = {
    "engine": LEGACY_EXECUTION_ENGINE,
    "lot_shares": FIXED_LOT_QUANTITY,
    "costs": "zero (no commission, stamp duty, transfer fee or slippage)",
    "rules": "none (no T+1, no price limits; a missing Raw bar is reported, not skipped)",
    "fill": "next official trading day Raw open",
    "price_convention": "hfq_research_raw_execution_raw_mark",
    "status": "legacy-frozen; canonical path is kernel_execution.CanonicalPortfolioRunner",
}


@dataclass
class ExecutionResult:
    order: Order
    fill: Fill


@dataclass
class PortfolioExecutor:
    """Turns consumed Signals into filled Orders against the ledger."""

    ledger: PortfolioLedger
    backtest_run_id: str
    quantity: int = FIXED_LOT_QUANTITY
    orders: list[Order] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    rejected: list[tuple[Signal, str]] = field(default_factory=list)
    _seq: int = 0

    def _next_ids(self) -> tuple[str, str]:
        self._seq += 1
        return (
            f"{self.backtest_run_id}:order:{self._seq:06d}",
            f"{self.backtest_run_id}:fill:{self._seq:06d}",
        )

    def execute_signal(self, signal: Signal, exec_bar: Bar) -> ExecutionResult | None:
        """Execute one signal at ``exec_bar.open`` (the next trading day's bar).

        Returns the ExecutionResult, or None if the signal is HOLD or the order
        is rejected (insufficient cash / no sellable position / stale listing).
        """
        if signal.listing_id != exec_bar.listing_id:
            self.rejected.append((signal, "listing_mismatch"))
            return None
        if signal.action == SignalAction.ENTRY:
            return self._enter(signal, exec_bar)
        if signal.action == SignalAction.EXIT:
            return self._exit(signal, exec_bar)
        return None  # HOLD: research observation only, no order

    def _enter(self, signal: Signal, exec_bar: Bar) -> ExecutionResult | None:
        price = exec_bar.open
        cost = price * self.quantity
        if self.ledger.current_cash < cost:
            self.rejected.append((signal, "insufficient_cash"))
            return None
        return self._fill(signal, exec_bar, OrderSide.BUY, price)

    def _exit(self, signal: Signal, exec_bar: Bar) -> ExecutionResult | None:
        pos = self.ledger.positions.get(signal.listing_id)
        if pos is None or pos.quantity < self.quantity:
            self.rejected.append((signal, "insufficient_position"))
            return None
        return self._fill(signal, exec_bar, OrderSide.SELL, exec_bar.open)

    def _fill(
        self, signal: Signal, exec_bar: Bar, side: OrderSide, price
    ) -> ExecutionResult:
        order_id, fill_id = self._next_ids()
        order = Order(
            order_id=order_id,
            backtest_run_id=self.backtest_run_id,
            listing_id=signal.listing_id,
            side=side,
            quantity=self.quantity,
            order_date=signal.signal_date,      # decision day
            eligible_date=exec_bar.trade_date,  # next trading day
            price=price,
            status=OrderStatus.FILLED,
            filled_quantity=self.quantity,
        )
        fill = Fill(
            fill_id=fill_id,
            order_id=order_id,
            listing_id=signal.listing_id,
            side=side,
            quantity=self.quantity,
            price=price,
            fill_date=exec_bar.trade_date,
        )
        self.ledger.apply_fill(fill)
        self.orders.append(order)
        self.fills.append(fill)
        return ExecutionResult(order=order, fill=fill)
