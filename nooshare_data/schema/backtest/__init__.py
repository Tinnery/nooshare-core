"""backtest domain ORM models (logical owner: nooshare-backtest).

Physical DDL authority: nooshare-warehouse. Scope: the BacktestRun identity, its
frozen RunManifest, and the full canonical-kernel event chain — orders, fills,
trade lifecycles, allocations, exit events, cash ledger, position snapshots,
equity points, execution deviations and validation results.

Two rules shape this schema:

1. A completed run is immutable. Every table here is insert-once; the migration
   installs DB-level triggers rejecting UPDATE/DELETE, so "publish a corrected
   result" means a new backtest_run_id, never a silent overwrite.
2. Facts are stored as facts. A rejected order, a blocked exit, a stale mark and
   a failed validation check are rows with explicit reasons/statuses — absence of
   a row must never be read as "nothing went wrong".
"""

from nooshare_data.schema.backtest.backtest_run import BacktestRun
from nooshare_data.schema.backtest.execution_deviation import ExecutionDeviation
from nooshare_data.schema.backtest.order_fill import (
    FillEvent,
    OrderEvent,
    TradeFillAllocation,
)
from nooshare_data.schema.backtest.portfolio_state import (
    CashLedgerEntry,
    EquityPoint,
    PositionSnapshot,
)
from nooshare_data.schema.backtest.run_manifest import RunManifestRecord
from nooshare_data.schema.backtest.signal_evaluation import (
    SignalEvaluationRun,
    SignalEvaluationSummaryRow,
    SignalForwardReturnRow,
)
from nooshare_data.schema.backtest.trade_lifecycle import ExitEvent, TradeLifecycle
from nooshare_data.schema.backtest.validation_result import ValidationResult

__all__ = [
    "BacktestRun",
    "CashLedgerEntry",
    "EquityPoint",
    "ExecutionDeviation",
    "ExitEvent",
    "FillEvent",
    "OrderEvent",
    "PositionSnapshot",
    "RunManifestRecord",
    "SignalEvaluationRun",
    "SignalEvaluationSummaryRow",
    "SignalForwardReturnRow",
    "TradeFillAllocation",
    "TradeLifecycle",
    "ValidationResult",
]
