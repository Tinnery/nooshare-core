"""P1 multi-security Portfolio Backtest runner — LEGACY REFERENCE IMPLEMENTATION.

**Status: Legacy reference (B1 (b)).** This module is the P0 minimal execution
path kept exclusively for differential testing. It is NOT the canonical
execution kernel and must not gain new execution, cost or accounting semantics.

The canonical path is historical_runtime.kernel_execution.CanonicalPortfolioRunner,
which is used by all production entry points (CLI, Task, API).

Purpose of this legacy runner:
  - Provides the reference implementation for differential tests that prove
    the canonical kernel preserves P0 semantics when costs are zero.
  - Used by test_kernel_differential.py as the baseline comparison.
  - Once differential testing is no longer needed, this module is deleted.

Production usage:
  - All production code uses CanonicalPortfolioRunner via
    tasks/run_portfolio_backtest.py.
  - This runner is exported for backward compatibility but should not be used
    in new code.

Generalizes the P0 single-listing BacktestRunner to a Universe. The ledger and
executor are already keyed by listing_id, so multi-security is mostly about:
  - iterating each decision day signals ACROSS listings,
  - executing each at ITS OWN next official trading day open (per-listing),
  - reporting listings halted or missing on the execution day as not executed,
  - rejecting signals whose listing is outside the run universe,
  - freezing universe-scoped fingerprints for both market inputs.

B0 price/calendar contract (matrix.md §8.2): research context is the HFQ clock;
fills and final mark are the Raw clock. Both clocks share the official trading
calendar, carry their own provenance, and are fingerprinted separately.
B1: both clocks must carry valid sealed provenance; the legacy string opt-in is
gone and fingerprints are bound to clocks by identity, not list position.

Identity/hash Preflight is the SAME shared gate as P0 (verify_dataset), so a
StrategyRun consumed by a multi-listing run is verified identically.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.api import open_multi_session
from nooshare_core.backtest.historical_runtime.clock import DailyClock
from nooshare_core.backtest.historical_runtime.executor import (
    LEGACY_EXECUTION_ENGINE,
    LEGACY_EXECUTION_SEMANTICS,
    LEGACY_FILL_POLICY,
    PortfolioExecutor,
)
from nooshare_core.backtest.historical_runtime.ledger import PortfolioLedger
from nooshare_core.backtest.historical_runtime.manifest import (
    InputEvidenceFingerprint,
    Replayability,
    RunManifest,
)
from nooshare_core.backtest.historical_runtime.models import BacktestRun, StrategyRunRef
from nooshare_core.backtest.historical_runtime.runner import resolve_market_inputs, verify_dataset
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe


@dataclass
class PortfolioBacktestRunner:
    """Universe runner with an HFQ research clock and a Raw execution clock."""

    clock: DailyClock
    universe: Universe
    initial_cash: Decimal
    backtest_run_id: str
    # Legacy label for MultiListingSession only; never used as evidence.
    source_product: str = "market.daily_bar"
    raw_execution_clock: DailyClock | None = None

    def _resolve_inputs(self) -> tuple[DailyClock, DailyClock]:
        """Production input gate; overridden only by test-only runners."""
        return resolve_market_inputs(self.clock, self.raw_execution_clock)

    def run(
        self,
        dataset: SignalDataset,
        start_date: date,
        end_date: date,
        strategy_run_ref: StrategyRunRef | None = None,
    ) -> RunManifest:
        ref = verify_dataset(dataset, strategy_run_ref)
        research, execution = self._resolve_inputs()
        ledger = PortfolioLedger(self.backtest_run_id, self.initial_cash, start_date)
        executor = PortfolioExecutor(ledger=ledger, backtest_run_id=self.backtest_run_id)

        for day in research.iter_days(start_date, end_date):
            signals = dataset.signals_on(day)
            if not signals:
                continue
            exec_day = research.calendar.next_day(day)
            if exec_day is None:
                continue  # decided on the last day — nothing executes in range
            for signal in signals:
                if signal.listing_id not in self.universe:
                    executor.rejected.append((signal, "listing_not_in_universe"))
                    continue
                exec_bar = execution.bar_store.get_bar(signal.listing_id, exec_day)
                if exec_bar is None:
                    # Official trading day without a Raw bar: report not executed,
                    # never jump to a later visible bar for that listing.
                    executor.rejected.append((signal, "no_raw_bar_on_next_trading_day"))
                    continue
                executor.execute_signal(signal, exec_bar)

        final_prices = self._final_prices(end_date, execution)
        final_equity = ledger.total_equity(final_prices)
        execution_fp, research_fp = self._fingerprints(
            research, execution, start_date, end_date
        )
        fingerprints = [fp for fp in (execution_fp, research_fp) if fp is not None]

        manifest = RunManifest(
            backtest_run_id=self.backtest_run_id,
            strategy_run_ref=ref,
            listing_id=None,  # multi-security run: identity is the universe
            start_date=start_date,
            end_date=end_date,
            initial_cash=Decimal(self.initial_cash),
            input_fingerprints=fingerprints,
            execution_fingerprint_ref=execution_fp,
            research_fingerprint_ref=research_fp,
            execution_provenance=execution.seal,
            research_provenance=research.seal if research is not execution else None,
            replayability=Replayability.LIMITED,
            universe_tag=self.universe.tag(),
            universe_size=len(self.universe),
            execution_engine=LEGACY_EXECUTION_ENGINE,
            execution_semantics=dict(LEGACY_EXECUTION_SEMANTICS),
            fill_policy=LEGACY_FILL_POLICY,
        )
        manifest.finish(
            final_cash=ledger.current_cash,
            final_positions=ledger.positions,
            final_equity=final_equity,
            signal_count=dataset.row_count,
            order_count=len(executor.orders),
            fill_count=len(executor.fills),
            rejected_count=len(executor.rejected),
        )
        self._last_ledger = ledger
        self._last_executor = executor
        return manifest

    def build_backtest_run(self, manifest: RunManifest) -> BacktestRun:
        """The backtest_run identity record matching a finished manifest."""
        return BacktestRun(
            backtest_run_id=manifest.backtest_run_id,
            strategy_run_ref=manifest.strategy_run_ref,
            initial_cash=manifest.initial_cash,
            start_date=manifest.start_date,
            end_date=manifest.end_date,
            final_cash=manifest.final_cash,
            final_equity=manifest.final_equity,
            signal_dataset_fingerprint=manifest.strategy_run_ref.content_hash,
        )

    def _one_fingerprint(
        self, clock: DailyClock, start_date: date, end_date: date
    ) -> InputEvidenceFingerprint | None:
        session = open_multi_session(
            clock,
            self.universe,
            start_date,
            end_date,
            self.source_product,
        )
        try:
            return session.input_fingerprint()
        except ValueError:
            return None

    def _fingerprints(
        self,
        research: DailyClock,
        execution: DailyClock,
        start_date: date,
        end_date: date,
    ) -> tuple[InputEvidenceFingerprint | None, InputEvidenceFingerprint | None]:
        """Return (execution, research) fingerprints bound by clock identity."""
        execution_fp = self._one_fingerprint(execution, start_date, end_date)
        research_fp = (
            self._one_fingerprint(research, start_date, end_date)
            if research is not execution
            else None
        )
        return execution_fp, research_fp

    def _final_prices(
        self, end_date: date, execution: DailyClock
    ) -> dict[str, Decimal]:
        prices: dict[str, Decimal] = {}
        for lid in self.universe.listing_ids:
            bars = execution.bar_store.get_bars_as_of(lid, end_date)
            if bars:
                prices[lid] = Decimal(bars[-1].close)
        return prices
