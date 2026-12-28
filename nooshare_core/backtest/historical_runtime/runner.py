"""P0 Backtest Runner — consume an immutable Signal Dataset, produce a BacktestRun.

The runner is the Host portfolio-backtest loop. It NEVER generates signals and
NEVER imports Strategy: it consumes an already-published ``SignalDataset``
(Strategy immutable output) and executes it. This is the consumption half of
the cross-repo contract; the generation half lives in nooshare-strategy.

Loop semantics (p0-scratch-design §3.7):
  for each trading decision day D in [start, end]:
      take the dataset signals decided on D
      execute them at the OPEN of the next official trading day after D
This enforces time causality: a signal decided on D close cannot fill on D.

B0 price/calendar contract (matrix.md §8.2):
  - research context is the HFQ clock; fills and final mark are the Raw clock;
  - both clocks carry their own provenance and are fingerprinted separately;
  - time advances on the official trading calendar shared by both clocks;
  - a missing Raw bar on the next official day is reported as not executed,
    never replaced by a later visible bar.

B1: both clocks must carry a valid sealed provenance. The unprovenanced legacy
opt-in (``legacy_unprovenanced``) has been removed: a caller-supplied string is
not evidence, so the only admissible source labels are the sealed ones.

Preflight (historical-decision-runtime-construction.md, 数据与 Schema 所有权):
if the consumed dataset StrategyRun id / schema version / content hash do not
match the StrategyRunRef the run claims to consume, the run is REJECTED, not
silently adjusted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.api import HistoricalContextSession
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
from nooshare_core.backtest.historical_runtime.market_loader import is_hfq_source
from nooshare_core.backtest.historical_runtime.models import BacktestRun, StrategyRunRef
from nooshare_core.backtest.historical_runtime.provenance import verify
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset


class PreflightError(Exception):
    """Raised when a consumed Signal Dataset fails identity/hash verification."""


def _resolve_market_inputs(
    research_clock: DailyClock,
    execution_clock: DailyClock | None,
    *,
    expected_trust_domain: str,
) -> tuple[DailyClock, DailyClock]:
    """Shared input gate with an explicit trust-domain requirement.

    Production calls this with ``loader``. Differential-test-only wrappers may
    call it with ``test_fixture``; that path never lives in a production runner.
    """
    execution = execution_clock if execution_clock is not None else research_clock
    for role, clock in (("research", research_clock), ("execution", execution)):
        if clock.seal is None:
            raise ValueError(
                f"{role} clock has no valid sealed provenance; load it through "
                "the market loader (or a trusted fixture factory) and pass "
                "raw_execution_clock for the execution input"
            )
        if not verify(clock):
            raise ValueError(
                f"{role} clock seal verification failed: bars, calendar, "
                "labels or issuer signature changed after issuance"
            )
        if clock.seal.trust_domain != expected_trust_domain:
            raise ValueError(
                f"{role} clock seal trust_domain must be {expected_trust_domain!r}, "
                f"got {clock.seal.trust_domain!r}; production execution "
                "accepts loader-sealed clocks only"
            )

    research_seal = research_clock.seal
    execution_seal = execution.seal
    assert research_seal is not None and execution_seal is not None  # narrowed above

    if research_seal.calendar_source != "official" or execution_seal.calendar_source != "official":
        raise ValueError(
            "calendar_source must be the official trading calendar; "
            "bar-derived trading calendar is not authoritative"
        )
    if research_clock.calendar.trading_days != execution.calendar.trading_days:
        raise ValueError(
            "research and execution clocks must share the same official trading calendar"
        )

    if execution_clock is None:
        if is_hfq_source(research_seal.source_product):
            raise ValueError(
                "HFQ research bars cannot fund fills or mark; pass raw_execution_clock"
            )
    elif is_hfq_source(execution_seal.source_product):
        raise ValueError("execution and mark input must be Raw, not HFQ")
    return research_clock, execution


def resolve_market_inputs(
    research_clock: DailyClock,
    execution_clock: DailyClock | None,
) -> tuple[DailyClock, DailyClock]:
    """Production execution gate: loader-sealed clocks only."""
    return _resolve_market_inputs(
        research_clock, execution_clock, expected_trust_domain="loader"
    )


def verify_dataset(
    dataset: SignalDataset, ref: StrategyRunRef | None
) -> StrategyRunRef:
    """Shared Preflight gate: derive or verify the StrategyRun identity of a dataset.

    Used by both the single-listing (P0) and multi-listing (P1) runners so the
    identity/hash rejection rule is identical across phases.
    """
    if ref is None:
        return StrategyRunRef(
            strategy_run_id=dataset.strategy_run_id,
            schema_version=dataset.schema_version,
            content_hash=dataset.content_hash(),
        )
    if ref.strategy_run_id != dataset.strategy_run_id:
        raise PreflightError(
            f"strategy_run_id mismatch: ref={ref.strategy_run_id!r} "
            f"dataset={dataset.strategy_run_id!r}"
        )
    if ref.schema_version != dataset.schema_version:
        raise PreflightError(
            f"schema_version mismatch: ref={ref.schema_version!r} "
            f"dataset={dataset.schema_version!r}"
        )
    actual_hash = dataset.content_hash()
    if ref.content_hash != actual_hash:
        raise PreflightError(
            f"content_hash mismatch: ref={ref.content_hash[:12]} "
            f"dataset={actual_hash[:12]}"
        )
    return ref


@dataclass
class BacktestRunner:
    """Single-listing runner with an HFQ research clock and a Raw execution clock."""

    clock: DailyClock
    listing_id: str
    initial_cash: Decimal
    backtest_run_id: str
    # Legacy label for HistoricalContextSession only; never used as evidence.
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
        ref = self._preflight(dataset, strategy_run_ref)
        research, execution = self._resolve_inputs()
        ledger = PortfolioLedger(self.backtest_run_id, self.initial_cash, start_date)
        executor = PortfolioExecutor(ledger=ledger, backtest_run_id=self.backtest_run_id)

        for day in research.iter_days(start_date, end_date):
            signals = dataset.signals_on(day)
            if not signals:
                continue
            exec_day = research.calendar.next_day(day)
            if exec_day is None:
                continue  # decided on the last day — nothing to execute within range
            exec_bar = execution.bar_store.get_bar(self.listing_id, exec_day)
            if exec_bar is None:
                # Official trading day without a Raw bar: report every affected
                # signal as not executed; never advance to a later visible bar.
                for signal in signals:
                    executor.rejected.append((signal, "no_raw_bar_on_next_trading_day"))
                continue
            for signal in signals:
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
            listing_id=self.listing_id,
            start_date=start_date,
            end_date=end_date,
            initial_cash=Decimal(self.initial_cash),
            input_fingerprints=fingerprints,
            execution_fingerprint_ref=execution_fp,
            research_fingerprint_ref=research_fp,
            execution_provenance=execution.seal,
            research_provenance=research.seal if research is not execution else None,
            # P0 detects input change but cannot recover overwritten history.
            replayability=Replayability.LIMITED,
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

    def _preflight(
        self, dataset: SignalDataset, ref: StrategyRunRef | None
    ) -> StrategyRunRef:
        return verify_dataset(dataset, ref)

    def _one_fingerprint(
        self, clock: DailyClock, start_date: date, end_date: date
    ) -> InputEvidenceFingerprint | None:
        session = HistoricalContextSession(
            clock=clock,
            listing_id=self.listing_id,
            start_date=start_date,
            end_date=end_date,
            source_product=self.source_product,
        )
        try:
            return session.input_fingerprint()
        except ValueError:
            return None  # no market input in range; fingerprint omitted, not fabricated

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
        bars = execution.bar_store.get_bars_as_of(self.listing_id, end_date)
        if not bars:
            return {}
        return {self.listing_id: Decimal(bars[-1].close)}
