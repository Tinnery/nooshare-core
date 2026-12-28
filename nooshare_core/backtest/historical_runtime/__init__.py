"""Historical Runtime Host core and its public Python API.

This package holds the public Historical Runtime API,
the Plugin Contract (owned by Backtest, implemented by Strategy), the read-only
Signal Dataset consumer, the portfolio runners and the BacktestRun / RunManifest
producers.

Execution semantics (B1 convergence): the canonical path is
``kernel_execution.CanonicalPortfolioRunner``, which adapts a Signal Dataset and
the dual sealed clocks into ``execution.engine`` — the one canonical execution
kernel shared with the daily and intraday drivers. ``executor`` / ``ledger`` are
the frozen Legacy minimal P0 path kept only as the differential reference.

Design authority (nooshare-design):
  - implementation-docs/nooshare-backtest/p0-scratch-design.md
  - implementation-docs/nooshare-backtest/historical-decision-runtime-construction.md
  - architecture/matrix.md §4 (Host / Provider boundary)

Boundary rules enforced here:
  - Backtest does NOT import nooshare-strategy. The only cross-repo surface is
    the StrategyPlugin Protocol below plus the immutable Signal Dataset.
  - Decision/execution time causality: a signal decided on day D fills at the
    NEXT trading day's open (no same-day close->open lookahead).
  - Money/price are Decimal through the execution path (Bar, CostModel, Fill,
    Trade, Order/ExitEvent, Portfolio/Ledger/Equity); research scores and
    performance metrics remain float. Result JSON restores Decimal on read.
"""

from nooshare_core.backtest.historical_runtime.api import MultiListingSession, open_multi_session
from nooshare_core.backtest.historical_runtime.clock import (
    AsOfContext,
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.db_fact_digest import (
    DbDigestReport,
    verify_db_fact_digest,
)
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    CanonicalPortfolioRunner,
    EqualWeightAllocation,
    FixedCashAllocation,
    FixedFractionAllocation,
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.models import (
    BacktestRun,
    Bar,
    CashLedgerEntry,
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    PortfolioSnapshot,
    Position,
    Signal,
    SignalAction,
    StrategyRunRef,
)
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION, StrategyPlugin
# Legacy reference implementation — kept for differential testing only.
from nooshare_core.backtest.historical_runtime.portfolio_runner import PortfolioBacktestRunner
from nooshare_core.backtest.historical_runtime.stub_plugin import StubPlugin
from nooshare_core.backtest.historical_runtime.universe import Universe

__all__ = [
    "AsOfContext",
    "BacktestRun",
    "Bar",
    "CanonicalPortfolioRunner",
    "CashLedgerEntry",
    "CrossSectionContext",
    "DailyBarStore",
    "DailyClock",
    "DbDigestReport",
    "DecisionContext",
    "EqualWeightAllocation",
    "Fill",
    "FixedCashAllocation",
    "FixedFractionAllocation",
    "FixedSharesAllocation",
    "KernelExecutionConfig",
    "ListingIdentity",
    "PLUGIN_CONTRACT_VERSION",
    "PortfolioBacktestRunner",
    "MultiListingSession",
    "Order",
    "OrderSide",
    "OrderStatus",
    "Position",
    "PortfolioSnapshot",
    "Signal",
    "SignalAction",
    "StrategyPlugin",
    "StrategyRunRef",
    "StubPlugin",
    "TradingCalendar",
    "Universe",
    "open_multi_session",
    "verify_db_fact_digest",
]
