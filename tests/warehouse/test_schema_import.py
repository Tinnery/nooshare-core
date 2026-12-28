"""Verify all ORM models can be imported and metadata is complete."""

from nooshare_core.warehouse.schema import (
    Base,
    ExperimentDefinition,
    ExperimentVariantDefinition,
    # Market domain
    Listing, ListingNameHistory,
    DailyBar, IntradayBar,
    DailyAdjustmentFactor, DailyBarHFQ,
    TradingCalendar, CorporateAction,
    ListingPriceLimit, ListingRiskStatus,
    ListingShareCapital, ListingTradingStatus,
    # Tong domain
    StockDaily, IndexDaily, ETFDaily, DailyIngestManifest,
    Gbbq, GbbqQuarantine, SymbolMeta,
    G4ticTickRecord, G4ticTick, G4ticTickIngestManifest,
    # Ju domain
    JuAdjFactor, JuBalance, JuCashflow, JuDividend,
    JuFunds, JuIncome, JuIndexMember, JuIndices,
    JuIndustry, JuLimitRatio, JuPausedPeriod, JuPubDate,
    JuReportPeriod, JuStPeriod, JuStocks, JuNameHistory,
    JuTradingDay, JuValuation,
    # Iwen domain
    IwenLimitUp,
    # Finance domain
    FinanceBalanceSheet, FinanceIncomeStatement,
    FinanceCashFlow, FinanceQuarterlyReport,
    # Capital domain
    CapitalMarginTrading,
    # Cninfo domain
    CninfoPubDate,
)


def test_base_metadata_has_all_tables():
    """Verify Base.metadata contains all expected tables."""
    tables = set(Base.metadata.tables.keys())
    
    # Market domain (12 tables)
    market_tables = {
        "market.listing",
        "market.listing_name_history",
        "market.daily_bar",
        "market.intraday_bar",
        "market.daily_adjustment_factor",
        "market.daily_bar_hfq",
        "market.trading_calendar",
        "market.corporate_action",
        "market.listing_price_limit",
        "market.listing_risk_status",
        "market.listing_share_capital",
        "market.listing_trading_status",
    }
    
    # Tong domain (10 tables)
    tong_tables = {
        "tong.stock_daily",
        "tong.index_daily",
        "tong.etf_daily",
        "tong.daily_ingest_manifest",
        "tong.gbbq",
        "tong.gbbq_quarantine",
        "tong.symbol_meta",
        "tong.g4tic_tick_record",
        "tong.g4tic_tick",
        "tong.g4tic_tick_ingest_manifest",
    }
    
    # Ju domain (19 tables)
    ju_tables = {
        "ju.adj_factor",
        "ju.balance",
        "ju.cashflow",
        "ju.dividend",
        "ju.funds",
        "ju.income",
        "ju.index_member",
        "ju.indices",
        "ju.industry",
        "ju.limit_ratio",
        "ju.paused_period",
        "ju.pub_date",
        "ju.report_period",
        "ju.st_period",
        "ju.stocks",
        "ju.name_history",
        "ju.trading_day",
        "ju.valuation",
        "ju.valuation_daily",
    }
    
    # Iwen domain (1 table)
    iwen_tables = {"iwen.limit_up"}
    
    finance_tables = {
        "finance.balance_sheet", "finance.income_statement",
        "finance.cash_flow", "finance.quarterly_report",
    }
    capital_tables = {"capital.margin_trading"}
    cninfo_tables = {"cninfo.pub_date"}

    # P0 quant-research domains (strategy_lab owner: nooshare-strategy;
    # backtest owner: nooshare-backtest; physical DDL: nooshare-warehouse)
    strategy_lab_tables = {
        "strategy_lab.strategy_run",
        "strategy_lab.signal_dataset",
        "strategy_lab.experiment_definition",
        "strategy_lab.experiment_variant_definition",
        "strategy_lab.universe_dataset",
        "strategy_lab.universe_membership",
        "strategy_lab.signal_selection_day",
        "strategy_lab.signal_selection",
    }
    backtest_tables = {
        "backtest.backtest_run",
        "backtest.run_manifest",
        # canonical-kernel execution facts (revision 0008)
        "backtest.order_event",
        "backtest.fill_event",
        "backtest.trade_lifecycle",
        "backtest.trade_fill_allocation",
        "backtest.exit_event",
        "backtest.cash_ledger",
        "backtest.position_snapshot",
        "backtest.equity_point",
        "backtest.execution_deviation",
        "backtest.validation_result",
        # Signal Evaluation (research-only mode, revision 0011)
        "backtest.signal_evaluation_run",
        "backtest.signal_forward_return",
        "backtest.signal_evaluation_summary",
    }

    expected = (market_tables | tong_tables | ju_tables | iwen_tables
                | finance_tables | capital_tables | cninfo_tables
                | strategy_lab_tables | backtest_tables)
    assert tables == expected, f"Missing: {expected - tables}, Extra: {tables - expected}"


def test_model_count():
    """Verify total model count."""
    assert len(Base.metadata.tables) == 71, f"Expected 71 tables, got {len(Base.metadata.tables)}"


def test_strategy_run_references_the_universe_dataset_artifact():
    """A StrategyRun's research sample is a joinable reference, not only JSON."""
    from nooshare_core.warehouse.schema import StrategyRun

    column = StrategyRun.__table__.c.universe_dataset_id
    assert column.nullable is True
    foreign_keys = list(column.foreign_keys)
    assert len(foreign_keys) == 1
    assert foreign_keys[0].target_fullname == (
        "strategy_lab.universe_dataset.universe_dataset_id"
    )


def test_schema_constants():
    """Verify schema constants are defined."""
    from nooshare_core.warehouse.schema.base import (
        MARKET_SCHEMA, TONG_SCHEMA, JU_SCHEMA, IWEN_SCHEMA,
        FINANCE_SCHEMA, CAPITAL_SCHEMA, CNINFO_SCHEMA,
    )
    
    assert MARKET_SCHEMA == "market"
    assert TONG_SCHEMA == "tong"
    assert JU_SCHEMA == "ju"
    assert IWEN_SCHEMA == "iwen"
    assert FINANCE_SCHEMA == "finance"
    assert CAPITAL_SCHEMA == "capital"
    assert CNINFO_SCHEMA == "cninfo"
