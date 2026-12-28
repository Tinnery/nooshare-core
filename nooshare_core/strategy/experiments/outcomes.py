"""First-passage competing-event labels for exploratory event-time research.

The caller supplies future daily market-relative log-return innovations and a
volatility scale estimated strictly before the event time. The labeler never
loads prices, estimates volatility, fills missing sessions, or fits a model.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

OutcomeCode = Literal[0, 1, 2]
EventCause = Literal["upside", "downside"]


@dataclass(frozen=True)
class FirstPassageResult:
    """One event's observed risk intervals and first-passage outcome."""

    outcomes: tuple[OutcomeCode, ...]
    cumulative_excess_log_returns: tuple[float, ...]
    event_time: int | None
    cause: EventCause | None
    horizon: int
    observed_intervals: int
    mature: bool
    censored: bool
    barrier_sigma: float
    pre_event_daily_volatility: float


def first_passage_competing_risk(
    future_excess_log_returns: Sequence[float | None],
    *,
    pre_event_daily_volatility: float,
    barrier_sigma: float,
    horizon: int,
) -> FirstPassageResult:
    """Label the first upward/downward barrier crossing over a fixed horizon.

    Outcome codes match the competing-risk model:
      0 = event-free through this observed interval;
      1 = upside barrier reached first;
      2 = downside barrier reached first.

    At observed interval k, cumulative market-relative log return is compared
    with +/- barrier_sigma * pre_event_daily_volatility * sqrt(k). The
    volatility scale must have been computed using only observations available
    on or before the original decision time. It is never estimated from the
    future path.

    A missing/non-finite interval right-censors the path: no future observation
    after the gap is considered, and the sample is not marked mature. Fully
    observed paths with no crossing are event-free through horizon. An observed
    crossing is a complete competing event even when it occurs before horizon.

    This is a configurable research label, not a market rule or trading
    instruction. Barrier multiples must be registered before validation and
    selected without examining the final out-of-time period.
    """
    if (
        isinstance(pre_event_daily_volatility, bool)
        or not isinstance(pre_event_daily_volatility, (int, float))
        or not math.isfinite(float(pre_event_daily_volatility))
        or float(pre_event_daily_volatility) <= 0.0
    ):
        raise ValueError("pre_event_daily_volatility must be finite and > 0")
    if (
        isinstance(barrier_sigma, bool)
        or not isinstance(barrier_sigma, (int, float))
        or not math.isfinite(float(barrier_sigma))
        or float(barrier_sigma) <= 0.0
    ):
        raise ValueError("barrier_sigma must be finite and > 0")
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive integer")

    sigma = float(pre_event_daily_volatility)
    multiple = float(barrier_sigma)
    threshold_horizon = min(horizon, len(future_excess_log_returns))

    outcomes: list[OutcomeCode] = []
    cumulative_path: list[float] = []
    cumulative = 0.0
    event_time: int | None = None
    cause: EventCause | None = None
    censored = False

    for index in range(threshold_horizon):
        raw = future_excess_log_returns[index]
        if raw is None:
            censored = True
            break
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise TypeError(
                f"future excess return at interval {index + 1} must be a real number or None"
            )
        value = float(raw)
        if not math.isfinite(value):
            censored = True
            break

        cumulative += value
        step = index + 1
        cumulative_path.append(cumulative)
        barrier = multiple * sigma * math.sqrt(step)

        if cumulative >= barrier:
            outcomes.append(1)
            event_time = step
            cause = "upside"
            break
        if cumulative <= -barrier:
            outcomes.append(2)
            event_time = step
            cause = "downside"
            break

        outcomes.append(0)

    observed_intervals = len(outcomes)
    event_observed = event_time is not None
    mature = event_observed or (
        not censored and observed_intervals == horizon
    )
    if not event_observed and observed_intervals < horizon:
        censored = True

    return FirstPassageResult(
        outcomes=tuple(outcomes),
        cumulative_excess_log_returns=tuple(cumulative_path),
        event_time=event_time,
        cause=cause,
        horizon=horizon,
        observed_intervals=observed_intervals,
        mature=mature,
        censored=censored,
        barrier_sigma=multiple,
        pre_event_daily_volatility=sigma,
    )


__all__ = [
    "EventCause",
    "FirstPassageResult",
    "OutcomeCode",
    "first_passage_competing_risk",
]
