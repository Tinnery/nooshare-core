"""nooshare-warehouse ORM schema — unified re-export of all domain models."""

from nooshare_core.warehouse.schema.base import Base

# Market domain
from nooshare_core.warehouse.schema.market import (
    Listing, ListingNameHistory,
    DailyBar, IntradayBar,
    DailyAdjustmentFactor, DailyBarHFQ,
    TradingCalendar, CorporateAction,
    ListingPriceLimit, ListingRiskStatus,
    ListingShareCapital, ListingTradingStatus,
)

# Tong domain
from nooshare_core.warehouse.schema.tong import (
    StockDaily, IndexDaily, ETFDaily, DailyIngestManifest,
    Gbbq, GbbqQuarantine, SymbolMeta,
    G4ticTickRecord, G4ticTick, G4ticTickIngestManifest,
)

# Ju domain
from nooshare_core.warehouse.schema.ju import (
    JuAdjFactor, JuBalance, JuCashflow, JuDividend,
    JuFunds, JuIncome, JuIndexMember, JuIndices,
    JuIndustry, JuLimitRatio, JuPausedPeriod, JuPubDate,
    JuReportPeriod, JuStPeriod, JuStocks, JuNameHistory,
    JuTradingDay, JuValuation, JuValuationDaily,
)

# Iwen domain
from nooshare_core.warehouse.schema.iwen import IwenLimitUp

# Finance / Capital / Cninfo domains (uni-retirement cold/hot paths)
from nooshare_core.warehouse.schema.finance import (
    FinanceBalanceSheet, FinanceIncomeStatement,
    FinanceCashFlow, FinanceQuarterlyReport,
)
from nooshare_core.warehouse.schema.capital import CapitalMarginTrading
from nooshare_core.warehouse.schema.cninfo import CninfoPubDate

# P0 quant-research domains (Strategy Provider / Backtest Host)
from nooshare_core.warehouse.schema.strategy_lab import (
    ExperimentDefinition,
    ExperimentVariantDefinition,
    SignalDatasetRow,
    SignalSelectionDay,
    SignalSelectionRow,
    StrategyRun,
)
from nooshare_core.warehouse.schema.backtest import (
    BacktestRun,
    CashLedgerEntry,
    EquityPoint,
    ExecutionDeviation,
    ExitEvent,
    FillEvent,
    OrderEvent,
    PositionSnapshot,
    RunManifestRecord,
    SignalEvaluationRun,
    SignalEvaluationSummaryRow,
    SignalForwardReturnRow,
    TradeFillAllocation,
    TradeLifecycle,
    ValidationResult,
)

__all__ = [
    "Base",
    # market
    "Listing", "ListingNameHistory",
    "DailyBar", "IntradayBar",
    "DailyAdjustmentFactor", "DailyBarHFQ",
    "TradingCalendar", "CorporateAction",
    "ListingPriceLimit", "ListingRiskStatus",
    "ListingShareCapital", "ListingTradingStatus",
    # tong
    "StockDaily", "IndexDaily", "ETFDaily", "DailyIngestManifest",
    "Gbbq", "GbbqQuarantine", "SymbolMeta",
    "G4ticTickRecord", "G4ticTick", "G4ticTickIngestManifest",
    # ju
    "JuAdjFactor", "JuBalance", "JuCashflow", "JuDividend",
    "JuFunds", "JuIncome", "JuIndexMember", "JuIndices",
    "JuIndustry", "JuLimitRatio", "JuPausedPeriod", "JuPubDate",
    "JuReportPeriod", "JuStPeriod", "JuStocks", "JuNameHistory",
    "JuTradingDay", "JuValuation", "JuValuationDaily",
    # iwen
    "IwenLimitUp",
    # finance
    "FinanceBalanceSheet", "FinanceIncomeStatement",
    "FinanceCashFlow", "FinanceQuarterlyReport",
    # capital
    "CapitalMarginTrading",
    # cninfo
    "CninfoPubDate",
    # strategy_lab (P0)
    "ExperimentDefinition", "ExperimentVariantDefinition",
    "StrategyRun", "SignalDatasetRow",
    "SignalSelectionDay", "SignalSelectionRow",
    # backtest (P0 + canonical execution facts)
    "BacktestRun", "RunManifestRecord",
    "OrderEvent", "FillEvent", "TradeFillAllocation",
    "TradeLifecycle", "ExitEvent",
    "CashLedgerEntry", "PositionSnapshot", "EquityPoint",
    "ExecutionDeviation", "ValidationResult",
    "SignalEvaluationRun", "SignalForwardReturnRow", "SignalEvaluationSummaryRow",
]
