"""Plugin Contract v3 - StrategyPlugin / PortfolioAwarePlugin Protocols.

Contract v3 introduces PortfolioAwarePlugin (``manage_positions``). The base
StrategyPlugin Protocol is unchanged, so signal-only plugins remain valid.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.models import (
    IntentType,
    Order,
    OrderSide,
    PortfolioSnapshot,
    Position,
    PositionView,
    Signal,
    TradeIntent,
)
from nooshare_core.backtest.historical_runtime.plugin import (
    PLUGIN_CONTRACT_VERSION,
    PORTFOLIO_AWARE_SINCE_CONTRACT_VERSION,
    SUPPORTED_CONTRACT_VERSIONS,
    ContractVersionError,
    PluginContractViolation,
    PortfolioAwarePlugin,
    StrategyPlugin,
    check_contract_version,
    contract_version_allows_manage_positions,
    contract_version_is_loadable,
)


def test_contract_version_is_v3():
    assert PLUGIN_CONTRACT_VERSION == "3"
    assert PORTFOLIO_AWARE_SINCE_CONTRACT_VERSION == "3"
    assert SUPPORTED_CONTRACT_VERSIONS == ("1", "2", "3")


def test_strategy_plugin_protocol_unchanged():
    assert hasattr(StrategyPlugin, 'plugin_id')
    assert hasattr(StrategyPlugin, 'plugin_version')
    assert hasattr(StrategyPlugin, 'generate_signals')
    assert not hasattr(StrategyPlugin, 'manage_positions')


def test_portfolio_aware_plugin_protocol_has_manage_positions():
    assert hasattr(PortfolioAwarePlugin, 'manage_positions')
    assert hasattr(PortfolioAwarePlugin, 'plugin_id')
    assert hasattr(PortfolioAwarePlugin, 'generate_signals')


def test_signal_only_plugin_is_still_valid():
    class SignalOnlyPlugin:
        def plugin_id(self) -> str:
            return "signal-only"

        def plugin_version(self) -> str:
            return "1.0.0"

        def generate_signals(self, context: DecisionContext) -> list[Signal]:
            return []

    plugin = SignalOnlyPlugin()
    assert isinstance(plugin, StrategyPlugin)
    assert not isinstance(plugin, PortfolioAwarePlugin)


def test_portfolio_aware_plugin_implements_both_protocols():
    class PortfolioAwarePluginImpl:
        def plugin_id(self) -> str:
            return "portfolio-aware"

        def plugin_version(self) -> str:
            return "1.0.0"

        def generate_signals(self, context: DecisionContext) -> list[Signal]:
            return []

        def manage_positions(self, context, portfolio_snapshot):
            return []

    plugin = PortfolioAwarePluginImpl()
    assert isinstance(plugin, StrategyPlugin)
    assert isinstance(plugin, PortfolioAwarePlugin)


# --- contract version gate ----------------------------------------------------


def test_signal_only_runs_accept_v1_v2_v3_but_not_unknown_or_newer():
    for version in ("1", "2", "3"):
        check_contract_version(version, require_portfolio_aware=False)
    assert contract_version_is_loadable("1") and contract_version_is_loadable("2")
    assert not contract_version_is_loadable(None)
    assert not contract_version_is_loadable("4")
    with pytest.raises(ContractVersionError, match="no plugin contract_version"):
        check_contract_version(None, require_portfolio_aware=False)
    with pytest.raises(ContractVersionError, match="not supported"):
        check_contract_version("4", require_portfolio_aware=False)


def test_portfolio_aware_runs_require_v3_or_later():
    check_contract_version("3", require_portfolio_aware=True)
    assert contract_version_allows_manage_positions("3")
    assert not contract_version_allows_manage_positions("2")
    assert not contract_version_allows_manage_positions(None)
    with pytest.raises(ContractVersionError, match="predates manage_positions"):
        check_contract_version("2", require_portfolio_aware=True)


def test_plugin_contract_violation_names_the_offending_type():
    order = Order("o", "bt", "x", OrderSide.BUY, 100, date(2024, 1, 2), date(2024, 1, 3))
    exc = PluginContractViolation("thesis", 2, order)
    assert "Order" in str(exc) and "position 2" in str(exc) and "TradeIntent" in str(exc)


# --- TradeIntent and the frozen snapshot --------------------------------------


def test_trade_intent_validates_itself():
    with pytest.raises(ValueError, match="non-empty"):
        TradeIntent(IntentType.EXIT, "")
    with pytest.raises(ValueError, match="reason"):
        TradeIntent(IntentType.EXIT, "x", reason=123)  # type: ignore[arg-type]
    intent = TradeIntent("EXIT", "x")
    assert intent.intent_type is IntentType.EXIT  # str -> enum


def test_portfolio_snapshot_model_structure():
    snapshot = PortfolioSnapshot(
        backtest_run_id="bt-001",
        snapshot_date=date(2026, 1, 15),
        cash="100000.00",
        positions={
            "000001.SZ": Position(
                listing_id="000001.SZ",
                quantity=1000,
                average_cost=Decimal("10.50"),
            )
        },
    )
    assert snapshot.cash == Decimal("100000.00")
    assert snapshot.snapshot_date == date(2026, 1, 15)
    assert len(snapshot.positions) == 1
    view = snapshot.positions["000001.SZ"]
    assert isinstance(view, PositionView)
    assert view.listing_id == "000001.SZ" and view.quantity == 1000
    assert view.average_cost == Decimal("10.50") and view.sellable_shares == 1000


def test_portfolio_snapshot_is_an_independent_deeply_frozen_copy():
    mutable = Position(listing_id="x", quantity=100, average_cost=Decimal("10"))
    source = {"x": mutable}
    snapshot = PortfolioSnapshot("bt", date(2024, 1, 2), Decimal("1"), source)

    # Mutating the caller's objects afterwards does not reach the snapshot.
    mutable.quantity = 999
    source["y"] = Position(listing_id="y", quantity=1, average_cost=Decimal("1"))
    assert snapshot.positions["x"].quantity == 100
    assert set(snapshot.positions) == {"x"}

    with pytest.raises(TypeError):
        snapshot.positions["z"] = mutable  # type: ignore[index]
    with pytest.raises(TypeError):
        del snapshot.positions["x"]  # type: ignore[attr-defined]
    with pytest.raises(FrozenInstanceError):
        snapshot.positions["x"].quantity = 1  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.cash = Decimal("2")  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.positions = {}  # type: ignore[misc]


def test_position_view_keeps_quantities_consistent():
    with pytest.raises(ValueError, match="cannot exceed"):
        PositionView("x", 100, Decimal("1"), Decimal("1"), None, sellable_shares=101)
    with pytest.raises(ValueError, match=">= 0"):
        PositionView("x", -1, Decimal("1"), Decimal("1"), None, sellable_shares=0)
    view = PositionView(
        "x", 100, Decimal("10"), Decimal("9"), date(2024, 1, 2), 100, mark_price="12"
    )
    assert view.mark_price == Decimal("12")
    assert view.market_value() == Decimal("1200")
    assert view.unrealized_pnl() == Decimal("200")
    assert view.realized_pnl is None  # unknown, not fabricated as 0
    unmarked = PositionView("x", 100, Decimal("10"), Decimal("9"), None, 100)
    assert unmarked.market_value() is None and unmarked.unrealized_pnl() is None


def test_total_equity_uses_quantity_times_price():
    snapshot = PortfolioSnapshot(
        "bt", date(2024, 1, 2), Decimal("100"),
        {"a": Position("a", 10, Decimal("1")), "b": Position("b", 4, Decimal("2"))},
    )
    equity = snapshot.total_equity({"a": Decimal("2.5"), "b": Decimal("0.5")})
    assert equity == Decimal("100") + Decimal("25") + Decimal("2")
