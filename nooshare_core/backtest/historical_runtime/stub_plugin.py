"""Stub Plugin — fake signal source for Backtest SINGLE-REPO Host/Contract tests.

Per p0-scratch-design §1.5 and §3.4, the Stub Plugin exists only to exercise
the Host's internal collaboration (Clock -> Context -> Signal consumption ->
Executor -> Ledger) without depending on the Strategy repo or a database. It
MUST NOT be used as a substitute for the real cross-repo end-to-end acceptance,
which requires the Strategy repo's real dual-moving-average Plugin.

The Stub is deterministic: given the same sequence of decision days it emits the
same signals. It carries a fixed StrategyRun identity so the Host's dual-identity
plumbing (StrategyRun vs BacktestRun) is exercised even in single-repo tests.
"""

from __future__ import annotations

from collections.abc import Sequence

from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction

STUB_STRATEGY_RUN_ID = "stub-strategy-run"
STUB_SCHEMA_VERSION = "p0.v1"


class StubPlugin:
    """Emits an ENTRY signal every ``entry_interval`` decision days.

    The call counter advances once per ``generate_signals`` invocation, so the
    emitted schedule is a pure function of the order in which the caller feeds
    decision days — never of wall-clock time or external state. The caller here
    is Backtest's own test harness driving a single-listing context; production
    ``generate_signals`` calls come from Strategy's GenerateSignalRun Task.
    """

    def __init__(
        self,
        entry_interval: int = 5,
        strategy_run_id: str = STUB_STRATEGY_RUN_ID,
    ) -> None:
        if entry_interval < 1:
            raise ValueError("entry_interval must be >= 1")
        self._entry_interval = entry_interval
        self._strategy_run_id = strategy_run_id
        self._call_count = 0

    def plugin_id(self) -> str:
        return "stub-plugin"

    def plugin_version(self) -> str:
        return "0.1.0"

    def generate_signals(self, context: DecisionContext) -> Sequence[Signal]:
        self._call_count += 1
        if self._call_count % self._entry_interval != 0:
            return []
        # The Stub is a single-listing double: it decides on the first listing
        # the context covers and nothing else.
        listing_id = context.listing_ids[0]
        # Only emit when the decision day actually has a bar (a real decision
        # point). The signal is dated at the decision day; the Host executes it
        # at the NEXT trading day's open.
        if context.get_current_bar(listing_id) is None:
            return []
        return [
            Signal(
                strategy_run_id=self._strategy_run_id,
                listing_id=listing_id,
                signal_date=context.as_of_date,
                action=SignalAction.ENTRY,
                score=1.0,
                reason="stub-entry",
            )
        ]
