"""Cross-sectional signal-quality diagnostics over immutable Signal Datasets.

These statistics answer whether a scored signal carries ranking information.
They are deliberately separate from account-level Portfolio Backtest results.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from math import isfinite, sqrt
from statistics import mean, median
from typing import Protocol


class SignalLike(Protocol):
    listing_id: str
    signal_date: date
    action: object
    score: float | None


class SignalDatasetLike(Protocol):
    strategy_run_id: str
    signals: Sequence[SignalLike]


class ForwardReturnLike(Protocol):
    signal_id: str
    listing_id: str
    signal_date: date
    signal_type: str
    horizon_days: int
    status: str
    forward_return: object | None


@dataclass(frozen=True)
class DailySignalQuality:
    signal_date: date
    sample_count: int
    rank_ic: float | None
    top_quantile_return: float | None
    bottom_quantile_return: float | None
    top_bottom_spread: float | None

    def as_dict(self) -> dict[str, object]:
        return {
            "signal_date": self.signal_date.isoformat(),
            "sample_count": self.sample_count,
            "rank_ic": self.rank_ic,
            "top_quantile_return": self.top_quantile_return,
            "bottom_quantile_return": self.bottom_quantile_return,
            "top_bottom_spread": self.top_bottom_spread,
        }


@dataclass(frozen=True)
class SignalQualityHorizonSummary:
    horizon_days: int
    candidate_count: int
    scored_pair_count: int
    no_score_count: int
    no_observation_count: int
    eligible_day_count: int
    excluded_small_cross_section_day_count: int
    rank_ic_day_count: int
    mean_daily_rank_ic: float | None
    median_daily_rank_ic: float | None
    rank_ic_ir: float | None
    positive_rank_ic_rate: float | None
    mean_top_quantile_return: float | None
    mean_bottom_quantile_return: float | None
    mean_top_bottom_spread: float | None
    daily: tuple[DailySignalQuality, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "horizon_days": self.horizon_days,
            "candidate_count": self.candidate_count,
            "scored_pair_count": self.scored_pair_count,
            "no_score_count": self.no_score_count,
            "no_observation_count": self.no_observation_count,
            "eligible_day_count": self.eligible_day_count,
            "excluded_small_cross_section_day_count": self.excluded_small_cross_section_day_count,
            "rank_ic_day_count": self.rank_ic_day_count,
            "mean_daily_rank_ic": self.mean_daily_rank_ic,
            "median_daily_rank_ic": self.median_daily_rank_ic,
            "rank_ic_ir": self.rank_ic_ir,
            "positive_rank_ic_rate": self.positive_rank_ic_rate,
            "mean_top_quantile_return": self.mean_top_quantile_return,
            "mean_bottom_quantile_return": self.mean_bottom_quantile_return,
            "mean_top_bottom_spread": self.mean_top_bottom_spread,
            "daily": [item.as_dict() for item in self.daily],
        }


@dataclass(frozen=True)
class SignalQualityReport:
    strategy_run_id: str
    signal_actions: tuple[str, ...]
    quantile: float
    min_cross_section: int
    summaries: tuple[SignalQualityHorizonSummary, ...]

    def summary_for(self, horizon_days: int) -> SignalQualityHorizonSummary | None:
        return next(
            (item for item in self.summaries if item.horizon_days == horizon_days),
            None,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "strategy_run_id": self.strategy_run_id,
            "signal_actions": list(self.signal_actions),
            "quantile": self.quantile,
            "min_cross_section": self.min_cross_section,
            "summaries": [item.as_dict() for item in self.summaries],
        }


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value))


def _average_ranks(values: Sequence[float]) -> list[float]:
    """Return one-based average ranks; equal values receive equal ranks."""
    ordered = sorted(range(len(values)), key=lambda index: (values[index], index))
    ranks = [0.0] * len(values)
    start = 0
    while start < len(ordered):
        end = start
        while end + 1 < len(ordered) and values[ordered[end + 1]] == values[ordered[start]]:
            end += 1
        average_rank = ((start + 1) + (end + 1)) / 2.0
        for position in range(start, end + 1):
            ranks[ordered[position]] = average_rank
        start = end + 1
    return ranks


def _pearson(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) != len(right) or len(left) < 2:
        return None
    left_mean = mean(left)
    right_mean = mean(right)
    left_delta = [value - left_mean for value in left]
    right_delta = [value - right_mean for value in right]
    left_ss = sum(value * value for value in left_delta)
    right_ss = sum(value * value for value in right_delta)
    if left_ss <= 0.0 or right_ss <= 0.0:
        return None
    covariance = sum(a * b for a, b in zip(left_delta, right_delta, strict=True))
    return covariance / sqrt(left_ss * right_ss)


def _rank_ic(scores: Sequence[float], returns: Sequence[float]) -> float | None:
    return _pearson(_average_ranks(scores), _average_ranks(returns))


def _finite_number(value: object | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _daily_summary(
    signal_date: date,
    pairs: Sequence[tuple[str, float, float]],
    *,
    quantile: float,
) -> DailySignalQuality:
    scores = [item[1] for item in pairs]
    returns = [item[2] for item in pairs]
    rank_ic = _rank_ic(scores, returns)
    ranks = _average_ranks(scores)
    count = len(pairs)
    # Mid-rank percentiles avoid the endpoint bias of (rank - 1)/(n - 1),
    # which can put different numbers of observations in the top and bottom
    # tails when the cross-section size is not divisible by the quantile.
    rank_percentiles = [(rank - 0.5) / count for rank in ranks]
    bottom = [
        returns[index]
        for index, percentile in enumerate(rank_percentiles)
        if percentile < quantile
    ]
    top = [
        returns[index]
        for index, percentile in enumerate(rank_percentiles)
        if percentile >= 1.0 - quantile
    ]
    top_mean = mean(top) if top else None
    bottom_mean = mean(bottom) if bottom else None
    spread = (
        top_mean - bottom_mean
        if top_mean is not None and bottom_mean is not None
        else None
    )
    return DailySignalQuality(
        signal_date=signal_date,
        sample_count=count,
        rank_ic=rank_ic,
        top_quantile_return=top_mean,
        bottom_quantile_return=bottom_mean,
        top_bottom_spread=spread,
    )


def evaluate_cross_sectional_signal_quality(
    dataset: SignalDatasetLike,
    forward_returns: Iterable[ForwardReturnLike],
    *,
    signal_actions: Sequence[str] = ("ENTRY",),
    quantile: float = 0.2,
    min_cross_section: int = 5,
) -> SignalQualityReport:
    """Evaluate score ranking information against already-computed forward returns.

    Signal IDs follow the immutable evaluator contract:
    strategy_run_id plus a zero-based ordinal padded to six digits. The ordinal
    indexes dataset.signals in canonical dataset order. IDs and row identity
    fields are checked before any statistics are calculated.

    Cross-sectional observations are grouped by decision date and horizon.
    Rank IC and top/bottom quantile returns are calculated per date, then
    averaged equally across eligible dates. The function does not pool all
    signal events into one pseudo-independent cross-section.

    The default action filter evaluates ENTRY signals only. EXIT/HOLD signals
    have different semantics and should be studied separately.
    """
    if not 0.0 < quantile <= 0.5:
        raise ValueError("quantile must be in (0, 0.5]")
    if (
        isinstance(min_cross_section, bool)
        or not isinstance(min_cross_section, int)
        or min_cross_section < 3
    ):
        raise ValueError("min_cross_section must be an integer >= 3")
    actions = tuple(sorted({_enum_value(item) for item in signal_actions}))
    if not actions:
        raise ValueError("at least one signal action is required")

    prefix = f"{dataset.strategy_run_id}:"
    signals_by_id = {
        f"{prefix}{ordinal:06d}": signal
        for ordinal, signal in enumerate(dataset.signals)
    }
    grouped: dict[int, dict[date, list[tuple[str, float, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    candidate_counts: dict[int, int] = defaultdict(int)
    no_score_counts: dict[int, int] = defaultdict(int)
    no_observation_counts: dict[int, int] = defaultdict(int)
    seen: set[tuple[int, date, str]] = set()

    for row in forward_returns:
        if not row.signal_id.startswith(prefix):
            raise ValueError(
                f"forward-return row {row.signal_id!r} belongs to another StrategyRun"
            )
        signal = signals_by_id.get(row.signal_id)
        if signal is None:
            raise ValueError(f"forward-return row references unknown signal {row.signal_id!r}")
        action = _enum_value(signal.action)
        if action not in actions:
            continue
        if (
            row.listing_id != signal.listing_id
            or row.signal_date != signal.signal_date
            or row.signal_type != action
        ):
            raise ValueError(f"forward-return identity mismatch for {row.signal_id!r}")

        horizon = int(row.horizon_days)
        candidate_counts[horizon] += 1
        key = (horizon, row.signal_date, row.listing_id)
        if key in seen:
            raise ValueError(
                "duplicate listing in one signal-date/horizon cross-section: "
                f"{row.signal_date} / {row.listing_id} / H{horizon}"
            )
        seen.add(key)

        score = _finite_number(signal.score)
        forward_return = _finite_number(row.forward_return)
        if score is None:
            no_score_counts[horizon] += 1
        if row.status != "OK" or row.forward_return is None or forward_return is None:
            no_observation_counts[horizon] += 1
            continue
        if score is None:
            continue
        grouped[horizon][row.signal_date].append(
            (row.listing_id, score, forward_return)
        )

    summaries: list[SignalQualityHorizonSummary] = []
    horizons = sorted(set(candidate_counts) | set(grouped))
    for horizon in horizons:
        daily: list[DailySignalQuality] = []
        scored_pair_count = sum(len(items) for items in grouped[horizon].values())
        excluded_small_cross_section_day_count = 0
        for signal_date, pairs in sorted(grouped[horizon].items()):
            if len(pairs) < min_cross_section:
                excluded_small_cross_section_day_count += 1
                continue
            daily.append(_daily_summary(signal_date, pairs, quantile=quantile))

        rank_ics = [item.rank_ic for item in daily if item.rank_ic is not None]
        top_returns = [
            item.top_quantile_return
            for item in daily
            if item.top_quantile_return is not None
        ]
        bottom_returns = [
            item.bottom_quantile_return
            for item in daily
            if item.bottom_quantile_return is not None
        ]
        spreads = [
            item.top_bottom_spread
            for item in daily
            if item.top_bottom_spread is not None
        ]
        ic_mean = mean(rank_ics) if rank_ics else None
        ic_std = (
            (
                sum((value - ic_mean) ** 2 for value in rank_ics)
                / (len(rank_ics) - 1)
            ) ** 0.5
            if ic_mean is not None and len(rank_ics) > 1
            else None
        )
        summaries.append(
            SignalQualityHorizonSummary(
                horizon_days=horizon,
                candidate_count=candidate_counts[horizon],
                scored_pair_count=scored_pair_count,
                no_score_count=no_score_counts[horizon],
                no_observation_count=no_observation_counts[horizon],
                eligible_day_count=len(daily),
                excluded_small_cross_section_day_count=excluded_small_cross_section_day_count,
                rank_ic_day_count=len(rank_ics),
                mean_daily_rank_ic=ic_mean,
                median_daily_rank_ic=median(rank_ics) if rank_ics else None,
                rank_ic_ir=(
                    ic_mean / ic_std
                    if ic_mean is not None and ic_std is not None and ic_std > 0.0
                    else None
                ),
                positive_rank_ic_rate=(
                    sum(value > 0.0 for value in rank_ics) / len(rank_ics)
                    if rank_ics
                    else None
                ),
                mean_top_quantile_return=mean(top_returns) if top_returns else None,
                mean_bottom_quantile_return=(
                    mean(bottom_returns) if bottom_returns else None
                ),
                mean_top_bottom_spread=mean(spreads) if spreads else None,
                daily=tuple(daily),
            )
        )

    return SignalQualityReport(
        strategy_run_id=dataset.strategy_run_id,
        signal_actions=actions,
        quantile=quantile,
        min_cross_section=min_cross_section,
        summaries=tuple(summaries),
    )


__all__ = [
    "DailySignalQuality",
    "SignalQualityHorizonSummary",
    "SignalQualityReport",
    "evaluate_cross_sectional_signal_quality",
]
