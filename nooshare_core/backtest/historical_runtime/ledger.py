"""LEGACY minimal P0 portfolio ledger: cash + positions, Decimal-only.

**Status: Legacy, frozen (B1 (b)).** Kept only as the reference book for the
legacy fixed-lot executor and its differential tests. The canonical accounting
implementation is ``accounting.accounting.Portfolio`` (lots, T+1 eligibility,
costs, stale-mark handling, equity points), reached through
``historical_runtime.kernel_execution``. Do not add semantics here.

P0 scope (p0-scratch-design §1.3, §3.6): track cash and position quantity /
average cost only. No equity curve, no corporate actions, no fees (commission
is zero), no T+1 sell eligibility, no price limits.

Accounting invariant (asserted by tests and by the independent reference model):
    cash == sum(all CashLedgerEntry.amount)
where the initial deposit is itself recorded as an ``initial`` entry. Every BUY
decreases cash by ``qty*price + commission``; every SELL increases cash by
``qty*price - commission``. Position average cost is the running weighted cost;
realized PnL on a SELL is ``(price - avg_cost) * qty``.

IDs are generated deterministically (counter-based, prefixed by the BacktestRun
id) so a replayed run produces byte-identical manifests.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.models import (
    CashLedgerEntry,
    Fill,
    OrderSide,
    PortfolioSnapshot,
    Position,
)


class PortfolioLedger:
    """Cash + position book for a single BacktestRun."""

    def __init__(self, backtest_run_id: str, initial_cash: Decimal, start_date: date) -> None:
        self.backtest_run_id = backtest_run_id
        self.initial_cash = Decimal(initial_cash)
        self.positions: dict[str, Position] = {}
        self.cash_entries: list[CashLedgerEntry] = []
        self.fills: list[Fill] = []
        self._entry_seq = 0
        # Record the initial deposit as the opening ledger entry so that
        # cash == sum(entries) holds from the very first state.
        self._record_cash(self.initial_cash, start_date, "initial", "initial deposit", None)

    # -- cash -------------------------------------------------------------

    @property
    def current_cash(self) -> Decimal:
        return sum((e.amount for e in self.cash_entries), Decimal("0"))

    def _next_entry_id(self) -> str:
        self._entry_seq += 1
        return f"{self.backtest_run_id}:cash:{self._entry_seq:06d}"

    def _record_cash(
        self,
        amount: Decimal,
        entry_date: date,
        reference_type: str,
        description: str,
        reference_id: str | None,
    ) -> CashLedgerEntry:
        entry = CashLedgerEntry(
            entry_id=self._next_entry_id(),
            backtest_run_id=self.backtest_run_id,
            entry_date=entry_date,
            amount=Decimal(amount),
            description=description,
            reference_type=reference_type,
            reference_id=reference_id,
        )
        self.cash_entries.append(entry)
        return entry

    # -- fills ------------------------------------------------------------

    def apply_fill(self, fill: Fill) -> None:
        """Apply a fill to cash and positions. BUY spends cash, SELL returns it."""
        gross = Decimal(fill.quantity) * Decimal(fill.price)
        commission = Decimal(fill.commission)
        if fill.side == OrderSide.BUY:
            cash_amount = -(gross + commission)
            self._apply_buy(fill, gross, commission)
        elif fill.side == OrderSide.SELL:
            cash_amount = gross - commission
            self._apply_sell(fill, gross, commission)
        else:  # pragma: no cover - OrderSide is an enum of BUY/SELL only
            raise ValueError(f"unknown order side {fill.side!r}")
        self.fills.append(fill)
        self._record_cash(
            cash_amount,
            fill.fill_date,
            "fill",
            f"{fill.side.value} {fill.quantity} {fill.listing_id} @ {fill.price}",
            fill.fill_id,
        )

    def _apply_buy(self, fill: Fill, gross: Decimal, commission: Decimal) -> None:
        pos = self.positions.get(fill.listing_id)
        if pos is None:
            pos = Position(listing_id=fill.listing_id, quantity=0, average_cost=Decimal("0"))
            self.positions[fill.listing_id] = pos
        # Weighted average cost including commission on the new lot.
        new_qty = pos.quantity + fill.quantity
        total_cost = pos.average_cost * pos.quantity + gross + commission
        pos.quantity = new_qty
        pos.average_cost = (total_cost / Decimal(new_qty)) if new_qty else Decimal("0")

    def _apply_sell(self, fill: Fill, gross: Decimal, commission: Decimal) -> None:
        pos = self.positions.get(fill.listing_id)
        if pos is None or pos.quantity < fill.quantity:
            raise ValueError(
                f"cannot SELL {fill.quantity} of {fill.listing_id}: "
                f"position {0 if pos is None else pos.quantity}"
            )
        realized = (Decimal(fill.price) - pos.average_cost) * fill.quantity - commission
        pos.realized_pnl += realized
        pos.quantity -= fill.quantity
        if pos.quantity == 0:
            # Keep a zero position out of the book; realized PnL is preserved on
            # the fills/ledger history.
            del self.positions[fill.listing_id]

    # -- snapshots --------------------------------------------------------

    def snapshot(self, snapshot_date: date) -> PortfolioSnapshot:
        """Point-in-time copy of cash + positions (positions shared by ref is
        fine for P0 snapshots since they are taken at the end of a run)."""
        return PortfolioSnapshot(
            backtest_run_id=self.backtest_run_id,
            snapshot_date=snapshot_date,
            cash=self.current_cash,
            positions=dict(self.positions),
        )

    def total_equity(self, prices: dict[str, Decimal]) -> Decimal:
        market_value = sum(
            (p.market_value(prices.get(lid, Decimal("0"))) for lid, p in self.positions.items()),
            Decimal("0"),
        )
        return self.current_cash + market_value
