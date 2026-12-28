"""Test-only execution entries for differential/acceptance tests (B1 hardening).

Production ``BacktestRunner`` / ``PortfolioBacktestRunner`` accept loader-sealed
clocks only. Tests that drive hand-built, hand-computable fixtures use these
subclasses, which switch the *same* gate to the ``test_fixture`` domain. They
live under tests/ and are never imported by production modules or CLI/Task code.
"""

from __future__ import annotations

from nooshare_core.backtest.historical_runtime.clock import DailyClock
from nooshare_core.backtest.historical_runtime.kernel_execution import CanonicalPortfolioRunner
from nooshare_core.backtest.historical_runtime.portfolio_runner import PortfolioBacktestRunner
from nooshare_core.backtest.historical_runtime.runner import _resolve_market_inputs
from nooshare_core.backtest.historical_runtime.runner import BacktestRunner



def resolve_test_market_inputs(
    research_clock: DailyClock,
    execution_clock: DailyClock | None,
) -> tuple[DailyClock, DailyClock]:
    """Differential-test gate: identical checks, test_fixture seals only."""
    return _resolve_market_inputs(
        research_clock, execution_clock, expected_trust_domain="test_fixture"
    )


class FixtureBacktestRunner(BacktestRunner):
    """Single-listing runner for trusted test_fixture-sealed clocks."""

    def _resolve_inputs(self) -> tuple[DailyClock, DailyClock]:
        return resolve_test_market_inputs(self.clock, self.raw_execution_clock)


class FixturePortfolioBacktestRunner(PortfolioBacktestRunner):
    """Universe runner for trusted test_fixture-sealed clocks."""

    def _resolve_inputs(self) -> tuple[DailyClock, DailyClock]:
        return resolve_test_market_inputs(self.clock, self.raw_execution_clock)


class FixtureCanonicalPortfolioRunner(CanonicalPortfolioRunner):
    """Canonical-kernel runner for trusted test_fixture-sealed clocks."""

    def _resolve_inputs(self) -> tuple[DailyClock, DailyClock]:
        return resolve_test_market_inputs(self.clock, self.raw_execution_clock)
