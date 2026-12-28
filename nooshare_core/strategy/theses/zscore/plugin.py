"""ZScore threshold thesis — feature-input mode.

Implements the Backtest-owned StrategyPlugin contract (``generate_signals``).
The rule is a pure threshold on a published feature:

    zscore > entry_threshold  -> ENTRY
    otherwise                 -> silence (not an EXIT)

This thesis emits ENTRY only. It has no exit rule and does not invent one: an
ENTRY-only dataset must be consumed with an explicit exit policy, which the
GenerateSignalRun Task records on the StrategyRun.

Data discipline:

  * the z-score is read from the decision-day feature slice handed in by the
    context (``infrastructure.feature_reader`` reads the published Indicators
    product). This module never touches a database and never recomputes a
    z-score — a rolling window belongs to the feature product, not here;
  * a missing value is missing: it produces no signal. It is never treated as
    0.0 and never carried forward from an earlier day;
  * only listings that actually traded on the decision day are considered, so a
    suspension is not turned into a tradeable signal.
"""

from __future__ import annotations

from collections.abc import Sequence

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin  # noqa: F401  (contract conformance)

from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.thesis import Thesis, quantize_score
from nooshare_core.strategy.theses.zscore.params import ZScoreParams


class ZScoreThesis(Thesis):
    """Time-series z-score threshold entry detector."""

    NAME = "ZScore Threshold"
    PLUGIN_ID = "zscore"
    PLUGIN_VERSION = "0.2.0"

    def __init__(self, strategy_run_id: str, params: ZScoreParams | None = None) -> None:
        super().__init__(strategy_run_id)
        self.params = params if params is not None else ZScoreParams()

    def generate_signals(self, context: ThesisContext) -> Sequence[Signal]:
        column = self.params.column
        reason = f"{column}_{self.params.period}>{self.params.entry_threshold}"
        signals: list[Signal] = []
        for listing_id in context.tradable_listings():
            value = context.feature(listing_id, column)
            if value is None:
                continue
            if value <= self.params.entry_threshold:
                continue
            signals.append(
                Signal(
                    strategy_run_id=self.strategy_run_id,
                    listing_id=listing_id,
                    signal_date=context.as_of_date,
                    action=SignalAction.ENTRY,
                    score=quantize_score(value),
                    reason=reason,
                )
            )
        return signals
