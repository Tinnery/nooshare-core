"""SMA Cross thesis — market-input mode.

Implements the Backtest-owned StrategyPlugin contract (``generate_signals``).
The thesis is stateless and deterministic: it derives the short/long SMA and the
previous-day SMA relationship entirely from the decision context's close
history, so the same context always yields the same signal (no hidden run state,
no lookahead — the context only ever exposes bars up to and including the
decision day).

Signal rule (V1 slice):
  short SMA crosses ABOVE long SMA  -> ENTRY
  short SMA crosses BELOW long SMA  -> EXIT
A cross needs the previous day's two SMAs, so the first ``long_window + 1``
decision days produce no signal (warm-up).

One implementation serves both modes: it walks ``tradable_listings()`` and
applies the pure rule per listing, so a single-listing context and a Universe
cross-section behave identically and a suspended listing is skipped rather than
fabricated.

``score`` is intentionally None: a cross is a fact, not a ranking, and a fixed
None keeps the NUMERIC round-trip in the Signal Dataset content hash exact.
"""

from __future__ import annotations

from collections.abc import Sequence

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin  # noqa: F401  (contract conformance)

from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.sma.params import SmaCrossParams
from nooshare_core.strategy.theses.thesis import Thesis


def detect_sma_cross(
    closes: Sequence[float], short_window: int, long_window: int
) -> SignalAction | None:
    """Pure SMA-cross detection over a close series.

    Needs ``long_window + 1`` points so the previous day's two SMAs exist.
    Returns ENTRY on a golden cross, EXIT on a death cross, else None.
    Deterministic and side-effect free.
    """
    n = len(closes)
    if n < long_window + 1:
        return None
    short_now = sum(closes[-short_window:]) / short_window
    long_now = sum(closes[-long_window:]) / long_window
    short_prev = sum(closes[-short_window - 1 : -1]) / short_window
    long_prev = sum(closes[-long_window - 1 : -1]) / long_window
    if short_prev <= long_prev and short_now > long_now:
        return SignalAction.ENTRY
    if short_prev >= long_prev and short_now < long_now:
        return SignalAction.EXIT
    return None


class SmaCrossThesis(Thesis):
    """Dual moving-average cross signal generator."""

    NAME = "SMA Cross"
    PLUGIN_ID = "sma-cross"
    PLUGIN_VERSION = "0.1.0"

    def __init__(
        self, strategy_run_id: str, params: SmaCrossParams | None = None
    ) -> None:
        super().__init__(strategy_run_id)
        self.params = params if params is not None else SmaCrossParams()

    def generate_signals(self, context: ThesisContext) -> Sequence[Signal]:
        lookback = self.params.warmup_bars
        signals: list[Signal] = []
        # tradable_listings() is in canonical universe order, so the emitted
        # order is deterministic without an extra sort.
        for listing_id in context.tradable_listings():
            closes = [close for (_, close) in context.get_close_series(listing_id, lookback)]
            action = detect_sma_cross(
                closes, self.params.short_window, self.params.long_window
            )
            if action is None:
                continue
            signals.append(
                Signal(
                    strategy_run_id=self.strategy_run_id,
                    listing_id=listing_id,
                    signal_date=context.as_of_date,
                    action=action,
                    score=None,
                    reason=f"sma{self.params.short_window}x{self.params.long_window}",
                )
            )
        return signals
