"""nooshare-backtest: reproducible A-share backtest engine."""

__version__ = "0.4.0"

from .api.api import run_backtest
from .api.workflows import evaluate_signals, run_portfolio  # noqa: F401
from .market_data.clock import Session, phase_at, session_close, session_open, trading_date_of
from .api.artifact import (
    ReplayReport,
    RunFingerprint,
    ValidationCheck,
    ValidationError,
    ValidationReport,
    assert_valid,
    compare_runs,
    deserialize,
    fingerprint_of,
    output_hash,
    roundtrip_hash,
    serialize,
    validate_result,
)
from .domain.capability import (
    CapabilityIssue,
    CapabilityReport,
    RunMode,
    Severity,
    assess_daily_capabilities,
)
from .market_data.decision import (
    DecisionEvent,
    DecisionManifest,
    DecisionQuery,
    DecisionSource,
    StaticDecisionSource,
    daily_decision_events,
)
from .execution.engine import DecisionContext, run
from .execution.lifecycle import (
    build_result,
    create_exit_event,
    create_fill,
    create_order,
    update_exit_event_status,
    update_order_status,
)
from .execution.intraday import (
    EXECUTION_MODEL_ID,
    UNSUPPORTED_CAPABILITIES,
    IntradayDecision,
    TimeBarExecutionError,
    slices_from_events,
)
from .market_data.marketdata import (
    BarSemantics,
    Completeness,
    DailyBarPayload,
    EventType,
    MarketDataCapabilities,
    MarketDataManifest,
    MarketDataQuery,
    MarketDataSource,
    MarketEventEnvelope,
    OrderAction,
    OrderBookSnapshotPayload,
    OrderEventPayload,
    Precision,
    Resolution,
    Side,
    SortQuality,
    TimeBarPayload,
    TradeTickPayload,
    validate_event_sequence,
)
from .domain.models import (
    SCHEMA_VERSION,
    BacktestResult,
    Fill,
    Order,
    PositionView,
    TargetPortfolio,
    Trade,
    TradeFillAllocation,
    result_from_dict,
)
from .market_data.sources import (
    DailyBarSourceAdapter,
    InMemoryMarketDataSource,
    JsonlMarketDataSource,
)
from .api.request import (
    BacktestRequest,
    RequestError,
    RunOutcome,
    run_from_sources,
    run_from_targets,
)

__all__ = [
    # 共享交易生命周期
    "build_result", "create_exit_event", "create_fill", "create_order",
    "update_exit_event_status", "update_order_status",
    # 兼容入口
    "run_backtest", "run", "__version__", "SCHEMA_VERSION",
    "BacktestResult", "Order", "Fill", "Trade", "TradeFillAllocation",
    "TargetPortfolio", "PositionView", "DecisionContext", "result_from_dict",
    # WP1 行情契约
    "BarSemantics", "Completeness", "DailyBarPayload", "EventType",
    "MarketDataCapabilities", "MarketDataManifest", "MarketDataQuery",
    "MarketDataSource", "MarketEventEnvelope", "OrderAction",
    "OrderBookSnapshotPayload", "OrderEventPayload", "Precision",
    "Resolution", "Side", "SortQuality", "TimeBarPayload", "TradeTickPayload",
    "validate_event_sequence",
    # WP1 数据源
    "DailyBarSourceAdapter", "InMemoryMarketDataSource", "JsonlMarketDataSource",
    # WP2 决策契约
    "DecisionEvent", "DecisionManifest", "DecisionQuery", "DecisionSource",
    "StaticDecisionSource", "daily_decision_events",
    # WP4 时钟
    "Session", "phase_at", "session_close", "session_open", "trading_date_of",
    # WP7 能力预检
    "CapabilityIssue", "CapabilityReport", "RunMode", "Severity",
    "assess_daily_capabilities",
    # WP8 统一 API
    "BacktestRequest", "RequestError", "RunOutcome",
    "run_from_sources", "run_from_targets", "evaluate_signals", "run_portfolio",
    # WP5 区间 Bar 执行模型（run_timebar_backtest 为内部函数，统一入口为 engine.run）
    "EXECUTION_MODEL_ID", "UNSUPPORTED_CAPABILITIES", "IntradayDecision",
    "TimeBarExecutionError", "TimeBarOutcome",
    "slices_from_events",
    # WP9 产物 / 校验 / 重放
    "ReplayReport", "RunFingerprint", "ValidationCheck", "ValidationError",
    "ValidationReport", "assert_valid", "compare_runs", "deserialize",
    "fingerprint_of", "output_hash", "roundtrip_hash", "serialize",
    "validate_result",
]