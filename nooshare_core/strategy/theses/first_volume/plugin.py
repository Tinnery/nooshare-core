"""First Volume thesis — market-input mode, ENTRY only.

Implements the Backtest-owned StrategyPlugin contract (``generate_signals``).
"First volume" is an earlier signal than a z-score excursion: the first day a
listing's volume exceeds its ``baseline_days`` trailing average volume by
``volume_ratio_threshold``.

Semantics that matter for correctness:

* the baseline is the mean of the *previous* ``baseline_days`` bars, never
  including the decision day — no lookahead;
* an unobserved volume is not zero. If any baseline bar lacks a volume, or the
  baseline mean is zero, the thesis emits nothing: it cannot claim a ratio it
  did not observe;
* "first" means the first crossing, so a bar that was already above the
  threshold the day before does not re-signal;
* suspended days simply have no bar; the baseline is taken over the bars that
  exist as of the decision day, which is exactly what was observable.

One implementation serves a single listing and a whole cross-section: it walks
``tradable_listings()`` and applies the pure rule per listing. The rule itself is
deterministic and side-effect free.
"""

from __future__ import annotations

from collections.abc import Sequence

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin  # noqa: F401  (contract conformance)

from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.first_volume.params import FirstVolumeParams
from nooshare_core.strategy.theses.thesis import Thesis, quantize_score


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def first_volume_crossing(
    volumes: Sequence[float | None], baseline_days: int, threshold: float
) -> float | None:
    """Return today's volume ratio when it is the first crossing, else None.

    ``volumes`` is ordered oldest -> newest and ends with the decision day.
    Requires ``baseline_days + 2`` bars so the previous day's ratio exists too;
    with fewer bars there is no observable "previous ratio", so no signal.
    """
    if baseline_days < 1 or len(volumes) < baseline_days + 2:
        return None
    window = volumes[-(baseline_days + 2) :]
    if any(v is None for v in window):
        return None

    today = window[-1]
    baseline = _mean(window[1:-1])  # the baseline_days bars before today
    yesterday = window[-2]
    prev_baseline = _mean(window[0:-2])  # the baseline_days bars before yesterday
    if not baseline or not prev_baseline or today is None:
        return None

    ratio = float(today) / float(baseline)
    prev_ratio = float(yesterday) / float(prev_baseline)
    if ratio < threshold or prev_ratio >= threshold:
        return None
    return ratio


class FirstVolumeThesis(Thesis):
    """First-abnormal-volume entry signal generator (no exit rule).

    Exit policy is an explicit run-level decision; a pure entry detector that
    emits no EXIT makes that explicit instead of inventing a default exit.
    """

    NAME = "First Volume"
    PLUGIN_ID = "first-volume"
    PLUGIN_VERSION = "0.2.0"

    def __init__(
        self, strategy_run_id: str, params: FirstVolumeParams | None = None
    ) -> None:
        super().__init__(strategy_run_id)
        self.params = params if params is not None else FirstVolumeParams()

    def generate_signals(self, context: ThesisContext) -> Sequence[Signal]:
        lookback = self.params.warmup_bars
        reason = (
            f"first_volume>{self.params.volume_ratio_threshold}"
            f"x{self.params.baseline_days}d"
        )
        signals: list[Signal] = []
        for listing_id in context.tradable_listings():
            volumes = [bar.volume for bar in context.get_bars(listing_id, lookback)]
            ratio = first_volume_crossing(
                volumes, self.params.baseline_days, self.params.volume_ratio_threshold
            )
            if ratio is None:
                continue
            signals.append(
                Signal(
                    strategy_run_id=self.strategy_run_id,
                    listing_id=listing_id,
                    signal_date=context.as_of_date,
                    action=SignalAction.ENTRY,
                    # 6 decimals keeps the ratio readable; quantize_score binds it
                    # to the NUMERIC(20,8) column so the content hash survives the
                    # write/read round trip.
                    score=quantize_score(round(ratio, 6)),
                    reason=reason,
                )
            )
        return signals
