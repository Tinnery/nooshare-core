"""架构边界守护：CLI→Task→Unit 分层、唯一执行内核适配点、公开 API 冻结。

全部断言基于 AST，不依赖脆弱的源码文本匹配。

B1 收敛后的边界：执行/会计语义只有 canonical kernel 一份；historical_runtime
只能通过唯一适配模块 ``kernel_execution`` 引用它，内核不得反向依赖 Host，
Legacy 最小执行器保持冻结（仅作差分参照）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import nooshare_core.backtest
import nooshare_core.backtest.historical_runtime as historical_runtime

_PKG_ROOT = Path(nooshare_core.backtest.__file__).parent

# 基线快照（5955680）：顶层 __all__ 81 项、historical_runtime.__all__ 23 项。
_TOP_ALL_BASELINE = frozenset({
    "BacktestRequest",
    "BacktestResult",
    "BarSemantics",
    "CapabilityIssue",
    "CapabilityReport",
    "Completeness",
    "DailyBarPayload",
    "DailyBarSourceAdapter",
    "DecisionContext",
    "DecisionEvent",
    "DecisionManifest",
    "DecisionQuery",
    "DecisionSource",
    "EXECUTION_MODEL_ID",
    "EventType",
    "Fill",
    "InMemoryMarketDataSource",
    "IntradayDecision",
    "JsonlMarketDataSource",
    "MarketDataCapabilities",
    "MarketDataManifest",
    "MarketDataQuery",
    "MarketDataSource",
    "MarketEventEnvelope",
    "Order",
    "OrderAction",
    "OrderBookSnapshotPayload",
    "OrderEventPayload",
    "PositionView",
    "Precision",
    "ReplayReport",
    "RequestError",
    "Resolution",
    "RunFingerprint",
    "RunMode",
    "RunOutcome",
    "SCHEMA_VERSION",
    "Session",
    "Severity",
    "Side",
    "SortQuality",
    "StaticDecisionSource",
    "TargetPortfolio",
    "TimeBarExecutionError",
    "TimeBarOutcome",
    "TimeBarPayload",
    "Trade",
    "TradeFillAllocation",
    "TradeTickPayload",
    "UNSUPPORTED_CAPABILITIES",
    "ValidationCheck",
    "ValidationError",
    "ValidationReport",
    "__version__",
    "assert_valid",
    "assess_daily_capabilities",
    "build_result",
    "compare_runs",
    "create_exit_event",
    "create_fill",
    "create_order",
    "daily_decision_events",
    "evaluate_signals",
    "evaluate_signals",
    "deserialize",
    "fingerprint_of",
    "output_hash",
    "phase_at",
    "result_from_dict",
    "roundtrip_hash",
    "run",
    "run_backtest",
    "run_from_sources",
    "run_from_targets",
    "run_portfolio",
    "run_portfolio",
    "serialize",
    "session_close",
    "session_open",
    "slices_from_events",
    "trading_date_of",
    "update_exit_event_status",
    "update_order_status",
    "validate_event_sequence",
    "validate_result",
})
_HR_ALL_BASELINE = frozenset({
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
    "MultiListingSession",
    "Order",
    "OrderSide",
    "OrderStatus",
    "PLUGIN_CONTRACT_VERSION",
    "PortfolioBacktestRunner",
    "PortfolioSnapshot",
    "Position",
    "Signal",
    "SignalAction",
    "StrategyPlugin",
    "StrategyRunRef",
    "StubPlugin",
    "TradingCalendar",
    "Universe",
    "open_multi_session",
    "verify_db_fact_digest",
})


def _modules() -> dict[str, Path]:
    """返回包内模块名到文件路径的映射；__init__.py 记为包名本身。"""
    found: dict[str, Path] = {}
    for path in _PKG_ROOT.rglob("*.py"):
        name = "nooshare_core." + ".".join(path.relative_to(_PKG_ROOT.parent).with_suffix("").parts)
        if name.endswith(".__init__"):
            name = name[:-9]
        found[name] = path
    return found


def _package_imports(name: str, path: Path, modules: dict[str, Path]) -> set[str]:
    """解析单个模块在包内的 import 目标，统一为绝对模块名。"""
    parts = name.split(".") if path.name == "__init__.py" else name.split(".")[:-1]
    targets: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in modules:
                    targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = parts[: len(parts) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            if target in modules:
                targets.add(target)
    return targets


def test_tasks_do_not_import_cli() -> None:
    """Task 层不得反向依赖 Trigger（CLI），杜绝 Task→Trigger 依赖。"""
    modules = _modules()
    cli = "nooshare_core.backtest.cli"
    violations: list[tuple[str, str]] = []
    for path in sorted((_PKG_ROOT / "tasks").glob("*.py")):
        name = "nooshare_core." + ".".join(path.relative_to(_PKG_ROOT.parent).with_suffix("").parts)
        if name.endswith(".__init__"):
            name = name[:-9]
        for target in _package_imports(name, path, modules):
            if target == cli or target.startswith(cli + "."):
                violations.append((name, target))
    assert violations == [], f"tasks 反向依赖 cli: {violations}"


def test_package_has_no_import_cycle() -> None:
    """全包 import 依赖图无环（DFS 三色标记）。"""
    modules = _modules()
    graph = {
        name: _package_imports(name, path, modules) for name, path in modules.items()
    }
    color: dict[str, int] = {}
    cycles: list[tuple[str, str]] = []

    def visit(node: str) -> None:
        color[node] = 1
        for nxt in graph[node]:
            if color.get(nxt, 0) == 1:
                cycles.append((node, nxt))
            elif color.get(nxt, 0) == 0:
                visit(nxt)
        color[node] = 2

    for name in modules:
        if color.get(name, 0) == 0:
            visit(name)
    assert cycles == [], f"包内 import 环: {cycles}"


def _split_modules(modules: dict[str, Path]) -> tuple[set[str], set[str]]:
    """(historical_runtime modules, everything else in the package)."""
    hr = {
        name for name in modules
        if name.startswith("nooshare_core.backtest.historical_runtime")
    }
    top = {
        name for name in modules
        if name.startswith("nooshare_core.backtest.") and name not in hr
    }
    return hr, top


def _graph(modules: dict[str, Path]) -> dict[str, set[str]]:
    return {
        name: _package_imports(name, path, modules)
        for name, path in modules.items()
    }


# B1 收敛后的边界（historical-decision-runtime-construction.md B1 (a)(b)(d)）：
# 执行/会计语义只有 canonical kernel 一份；historical_runtime 通过**唯一适配模块**
# 把 Signal Dataset + 双时钟接进去，不得在别处重写执行语义，也不得让内核反向依赖 Host。
_KERNEL_ADAPTER = "nooshare_core.backtest.historical_runtime.kernel_execution"
# 执行与会计语义只有一份：只有适配模块可以引用这些模块。
_EXECUTION_SEMANTICS_MODULES = frozenset({
    "nooshare_core.backtest.accounting.accounting",
    "nooshare_core.backtest.accounting.costs",
    "nooshare_core.backtest.accounting.trades",
    "nooshare_core.backtest.domain.rules",
    "nooshare_core.backtest.execution.engine",
    "nooshare_core.backtest.execution.execution",
    "nooshare_core.backtest.execution.intraday",
    "nooshare_core.backtest.execution.kernel",
    "nooshare_core.backtest.execution.lifecycle",
})
# 结果值类型与精度原语是共享词汇：Host 的投影 / 校验 / 持久化模块可以引用，
# 因为它们只读取内核产出的事实，不重新实现执行或会计语义。
_SHARED_RESULT_TYPES = frozenset({
    "nooshare_core.backtest.accounting.money",
    "nooshare_core.backtest.domain.corporate_actions",
    "nooshare_core.backtest.domain.metrics",
    "nooshare_core.backtest.domain.models",
})
_SHARED_CONTRACT_TYPES = frozenset({
    "nooshare_core.backtest.historical_runtime.context",
    "nooshare_core.backtest.historical_runtime.models",
    "nooshare_core.backtest.historical_runtime.plugin",
    "nooshare_core.backtest.historical_runtime.signal_dataset",
})
_CANONICAL_KERNEL_SURFACE = (
    _EXECUTION_SEMANTICS_MODULES | _SHARED_RESULT_TYPES | _SHARED_CONTRACT_TYPES
)
_LEGACY_EXECUTION_MODULES = frozenset({
    "nooshare_core.backtest.historical_runtime.executor",
    "nooshare_core.backtest.historical_runtime.ledger",
})


def _kernel_imports_outside_adapter(graph: dict[str, set[str]]) -> list[tuple[str, str]]:
    """historical_runtime 中除适配模块外引用执行/会计语义的位置。"""
    return [
        (name, target)
        for name, targets in sorted(graph.items())
        if name.startswith("nooshare_core.backtest.historical_runtime")
        and name != _KERNEL_ADAPTER
        for target in sorted(targets)
        if target in _EXECUTION_SEMANTICS_MODULES
    ]


_KERNEL_PACKAGES = (
    "nooshare_core.backtest.accounting.",
    "nooshare_core.backtest.domain.",
    "nooshare_core.backtest.execution.",
    "nooshare_core.backtest.market_data.",
    "nooshare_core.backtest.adapters.",
)


def _reverse_dependencies(graph: dict[str, set[str]]) -> list[tuple[str, str]]:
    """canonical kernel / accounting / domain 反向依赖 Host 运行时的位置。

    Task 与 API 层是编排层，可以组合 Host 与内核；被禁止的是内核侧知道 Host
    存在——那会让执行语义再次分叉。
    """
    return [
        (name, target)
        for name, targets in sorted(graph.items())
        if name.startswith(_KERNEL_PACKAGES)
        for target in sorted(targets)
        if target.startswith("nooshare_core.backtest.historical_runtime")
    ]


def test_top_level_never_imports_historical_runtime() -> None:
    """唯一内核不知道 Host 运行时存在：适配是单向的。"""
    modules = _modules()
    leaks = _reverse_dependencies(_graph(modules))
    assert leaks == [], f"顶层反向依赖 historical_runtime: {leaks}"


def test_kernel_is_reached_only_through_the_single_adapter() -> None:
    """执行/会计语义只能被 kernel_execution 适配，杜绝第二处实现。"""
    modules = _modules()
    offenders = _kernel_imports_outside_adapter(_graph(modules))
    assert offenders == [], f"historical_runtime 绕过适配层引用执行语义: {offenders}"
    assert _KERNEL_ADAPTER in modules, "适配模块必须存在"


def test_adapter_stays_inside_the_public_kernel_surface() -> None:
    """适配层只依赖内核公开模块，不复制执行/会计实现。"""
    modules = _modules()
    targets = _graph(modules).get(_KERNEL_ADAPTER, set())
    outside = {
        target for target in targets
        if target.startswith("nooshare_core.backtest.")
        and not target.startswith("nooshare_core.backtest.historical_runtime")
        and target not in _CANONICAL_KERNEL_SURFACE
    }
    assert outside == set(), f"适配层依赖了内核公开面之外的模块: {sorted(outside)}"


def test_legacy_reference_modules_are_restored_for_differential_testing() -> None:
    """Legacy P0 reference implementations remain available as differential oracle."""
    modules = _modules()
    for name in sorted(_LEGACY_EXECUTION_MODULES):
        assert name in modules, f"Legacy 参考实现应保留: {name}"
    assert "nooshare_core.backtest.historical_runtime.portfolio_runner" in modules


def test_boundary_guards_detect_a_leak_in_nested_module() -> None:
    """负例：子包深处的越界 import 仍必须被发现（守卫不是空断言）。"""
    graph = {
        "nooshare_core.backtest.historical_runtime.runner": {
            "nooshare_core.backtest.execution.kernel"
        },
        "nooshare_core.backtest.execution.engine": {
            "nooshare_core.backtest.historical_runtime.runner"
        },
        _KERNEL_ADAPTER: {"nooshare_core.backtest.market_data.sources"},
    }
    assert _kernel_imports_outside_adapter(graph) == [
        ("nooshare_core.backtest.historical_runtime.runner", "nooshare_core.backtest.execution.kernel")
    ]
    assert _reverse_dependencies(graph) == [
        (
            "nooshare_core.backtest.execution.engine",
            "nooshare_core.backtest.historical_runtime.runner",
        )
    ]
    modules = {name: Path(f"{name.split('.')[-1]}.py") for name in graph}
    hr, top = _split_modules(modules)
    assert _KERNEL_ADAPTER in hr and "nooshare_core.backtest.execution.engine" in top


def test_public_all_sets_match_baseline() -> None:
    """顶层与 historical_runtime 的公开 API 集合与基线逐项一致。"""
    assert frozenset(nooshare_core.backtest.__all__) == _TOP_ALL_BASELINE
    assert frozenset(historical_runtime.__all__) == _HR_ALL_BASELINE
    assert len(nooshare_core.backtest.__all__) == 83
    # 23 -> 30: B1 收敛新增 canonical 运行入口与显式分配策略（kernel_execution），
    # 以及 Backtest 拥有并对外发布的 Plugin Contract 版本号。
    # 30 -> 31: Plugin Contract v2 增加通用只读决策上下文 DecisionContext，
    # 单标的 AsOfContext 与截面 CrossSectionContext 共用同一契约形状。
    # 31 -> 34: selection target 的 EqualWeightAllocation, and the G8
    # persisted-fact digest verifier (DbDigestReport, verify_db_fact_digest).
    assert len(historical_runtime.__all__) == 34
