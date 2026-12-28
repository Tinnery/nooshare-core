"""Signal Evaluation — research-only forward returns over a frozen Signal Dataset.

This is a separate Host mode from Portfolio Backtest and must never be confused
with one (task book §3.3, matrix.md §4):

  * it consumes an already published, immutable Signal Dataset;
  * it does NOT create cash, positions, orders, fills, equity or a ledger;
  * it has its OWN run identity (``evaluation_run_id``), never a BacktestRun id;
  * every number is a per-signal forward return with an explicit reference
    price, an explicit price convention and an explicit horizon in official
    trading days.

Honesty rules enforced here:
  * a signal whose observation day lies beyond the loaded window is NOT_MATURED,
    not zero and not dropped silently;
  * a listing with no bar on the observation day (suspension / missing data) is
    NO_BAR — the price is never carried forward from another day;
  * exclusions are counted per reason and reported next to the statistics, so a
    mean over 3 samples cannot masquerade as a mean over 300;
  * prices are research-convention (HFQ by default): forward returns are a
    research statistic, not an account return, and no cost, capacity or funding
    constraint is implied. Unsupported claims stay unsupported.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import random
from statistics import median

from nooshare_core.backtest.accounting.money import D, q6
from nooshare_core.backtest.historical_runtime.clock import DailyClock
from nooshare_core.backtest.historical_runtime.manifest import InputEvidenceFingerprint
from nooshare_core.backtest.historical_runtime.models import StrategyRunRef
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe

# Outcome vocabulary for one (signal, horizon) observation.
STATUS_OK = "OK"
STATUS_NOT_MATURED = "NOT_MATURED"
STATUS_NO_BAR = "NO_BAR"
STATUS_NO_REFERENCE = "NO_REFERENCE"

PRICE_CONVENTION_HFQ = "hfq_research"
REFERENCE_BASIS_DECISION_CLOSE = "decision_close"

DEFAULT_HORIZONS: tuple[int, ...] = (1, 5, 10, 20)


@dataclass(frozen=True)
class EvaluationConfig:
    """Explicit evaluation semantics — nothing here has a hidden default."""

    horizons: tuple[int, ...] = DEFAULT_HORIZONS
    price_convention: str = PRICE_CONVENTION_HFQ
    reference_basis: str = REFERENCE_BASIS_DECISION_CLOSE
    cluster_bootstrap_replicates: int = 1000
    cluster_bootstrap_seed: int = 42

    def __post_init__(self) -> None:
        if not self.horizons:
            raise ValueError("at least one horizon is required")
        if any(h <= 0 for h in self.horizons):
            raise ValueError("horizons must be positive trading-day counts")
        if self.reference_basis != REFERENCE_BASIS_DECISION_CLOSE:
            raise ValueError(
                f"unsupported reference basis {self.reference_basis!r}; "
                f"only {REFERENCE_BASIS_DECISION_CLOSE!r} is implemented"
            )
        if isinstance(self.cluster_bootstrap_replicates, bool) or not isinstance(
            self.cluster_bootstrap_replicates, int
        ):
            raise TypeError("cluster_bootstrap_replicates must be an integer")
        if not 0 <= self.cluster_bootstrap_replicates <= 100_000:
            raise ValueError("cluster_bootstrap_replicates must be in [0, 100000]")
        if isinstance(self.cluster_bootstrap_seed, bool) or not isinstance(
            self.cluster_bootstrap_seed, int
        ):
            raise TypeError("cluster_bootstrap_seed must be an integer")

    def as_dict(self) -> dict[str, object]:
        return {
            "horizons": list(self.horizons),
            "price_convention": self.price_convention,
            "reference_basis": self.reference_basis,
            "cluster_bootstrap_method": "listing_cluster_percentile",
            "cluster_bootstrap_replicates": self.cluster_bootstrap_replicates,
            "cluster_bootstrap_seed": self.cluster_bootstrap_seed,
            "confidence_level": 0.95,
        }


@dataclass(frozen=True)
class SignalForwardReturn:
    """One (signal, horizon) observation, including the non-observations."""

    signal_id: str
    listing_id: str
    signal_date: date
    signal_type: str
    horizon_days: int
    status: str
    reference_date: date | None = None
    reference_price: Decimal | None = None
    observation_date: date | None = None
    observation_price: Decimal | None = None
    forward_return: Decimal | None = None


@dataclass(frozen=True)
class HorizonSummary:
    """Per-horizon statistics over that horizon's OWN valid sample set."""

    horizon_days: int
    sample_count: int
    excluded_count: int
    mean_return: Decimal | None
    median_return: Decimal | None
    win_rate: Decimal | None
    min_return: Decimal | None
    max_return: Decimal | None
    exclusions: dict[str, int] = field(default_factory=dict)
    p10_return: Decimal | None = None
    p25_return: Decimal | None = None
    p75_return: Decimal | None = None
    p90_return: Decimal | None = None
    mean_ci_lower: Decimal | None = None
    mean_ci_upper: Decimal | None = None
    bootstrap_cluster_count: int = 0
    bootstrap_replicates: int = 0

    def as_dict(self) -> dict[str, object]:
        def dec(value: Decimal | None) -> str | None:
            return None if value is None else str(value)

        return {
            "horizon_days": self.horizon_days,
            "sample_count": self.sample_count,
            "excluded_count": self.excluded_count,
            "mean_return": dec(self.mean_return),
            "median_return": dec(self.median_return),
            "win_rate": dec(self.win_rate),
            "min_return": dec(self.min_return),
            "max_return": dec(self.max_return),
            "p10_return": dec(self.p10_return),
            "p25_return": dec(self.p25_return),
            "p75_return": dec(self.p75_return),
            "p90_return": dec(self.p90_return),
            "mean_ci_lower": dec(self.mean_ci_lower),
            "mean_ci_upper": dec(self.mean_ci_upper),
            "bootstrap_cluster_count": self.bootstrap_cluster_count,
            "bootstrap_replicates": self.bootstrap_replicates,
            "exclusions": dict(self.exclusions),
        }


@dataclass(frozen=True)
class SignalEvaluationResult:
    """An evaluation run: its own identity, inputs, rows and summaries.

    Two date windows are recorded independently:

      * cohort window (``start_date`` .. ``end_date``): inclusive filter on
        ``signal_date`` that selects which signals belong to the study sample;
      * observation window (``observation_start_date`` ..
        ``observation_end_date``): official trading days loaded for observing
        forward returns. It may extend past the cohort end.

    The legacy field names ``start_date`` / ``end_date`` are kept as the cohort
    window for wire compatibility; ``cohort_start_date`` / ``cohort_end_date``
    expose the same values with unambiguous names.
    """

    evaluation_run_id: str
    strategy_run_ref: StrategyRunRef
    config: EvaluationConfig
    start_date: date
    end_date: date
    observation_start_date: date
    observation_end_date: date
    universe_tag: str | None
    universe_size: int
    rows: tuple[SignalForwardReturn, ...]
    summaries: tuple[HorizonSummary, ...]
    input_fingerprint: InputEvidenceFingerprint | None = None
    replayability: str = "LIMITED"
    # Optional CPO event-level statistics from the immutable StrategyRun thesis_state.
    # Kept separate from Signal Dataset forward-return rows and Portfolio Backtest facts.
    event_evaluation: dict[str, object] | None = None

    @property
    def cohort_start_date(self) -> date:
        return self.start_date

    @property
    def cohort_end_date(self) -> date:
        return self.end_date

    @property
    def cohort_window(self) -> tuple[date, date]:
        return (self.start_date, self.end_date)

    @property
    def observation_window(self) -> tuple[date, date]:
        return (self.observation_start_date, self.observation_end_date)

    @property
    def signal_count(self) -> int:
        return len({row.signal_id for row in self.rows})

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def summary_for(self, horizon_days: int) -> HorizonSummary | None:
        for summary in self.summaries:
            if summary.horizon_days == horizon_days:
                return summary
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "evaluation_run_id": self.evaluation_run_id,
            "strategy_run_ref": {
                "strategy_run_id": self.strategy_run_ref.strategy_run_id,
                "schema_version": self.strategy_run_ref.schema_version,
                "content_hash": self.strategy_run_ref.content_hash,
            },
            "config": self.config.as_dict(),
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "cohort_window": {
                "start_date": self.start_date.isoformat(),
                "end_date": self.end_date.isoformat(),
            },
            "observation_start_date": self.observation_start_date.isoformat(),
            "observation_end_date": self.observation_end_date.isoformat(),
            "observation_window": {
                "start_date": self.observation_start_date.isoformat(),
                "end_date": self.observation_end_date.isoformat(),
            },
            "universe_tag": self.universe_tag,
            "universe_size": self.universe_size,
            "signal_count": self.signal_count,
            "row_count": self.row_count,
            "replayability": self.replayability,
            "input_fingerprint": (
                self.input_fingerprint.to_dict() if self.input_fingerprint else None
            ),
            "event_evaluation": self.event_evaluation,
            "summaries": [s.as_dict() for s in self.summaries],
        }


def _trading_day_index(clock: DailyClock) -> dict[date, int]:
    return {day: index for index, day in enumerate(clock.calendar.trading_days)}


def evaluate_signal_dataset(
    dataset: SignalDataset,
    research_clock: DailyClock,
    *,
    evaluation_run_id: str,
    config: EvaluationConfig | None = None,
    universe: Universe | None = None,
    strategy_run_ref: StrategyRunRef | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    input_fingerprint: InputEvidenceFingerprint | None = None,
) -> SignalEvaluationResult:
    """Compute per-signal forward returns over the official trading calendar.

    The observation day for horizon ``h`` is the trading day ``h`` positions
    after the signal date on the OFFICIAL calendar. Suspension or missing bars
    do not shift the horizon: they produce a NO_BAR exclusion, because quietly
    walking forward to the next available bar would silently redefine the
    horizon for exactly the signals whose behaviour matters most.

    ``start_date`` and ``end_date`` define the inclusive Signal Cohort Window:
    signals whose ``signal_date`` falls outside it are not part of this
    evaluation (they produce no rows at all). They do NOT truncate the
    Observation Window, which is the loaded official trading calendar
    ``days[0] .. days[-1]`` and may extend beyond the cohort end.
    """
    cfg = config or EvaluationConfig()
    scope = universe or Universe.of(dataset.listing_ids())
    days = research_clock.calendar.trading_days
    if not days:
        raise ValueError("the research clock has no trading days; nothing to evaluate")
    index = _trading_day_index(research_clock)

    signal_dates = [signal.signal_date for signal in dataset.signals]
    cohort_start = start_date or (min(signal_dates) if signal_dates else days[0])
    cohort_end = end_date or (max(signal_dates) if signal_dates else days[-1])
    if cohort_start > cohort_end:
        raise ValueError(
            f"cohort window start {cohort_start} is after end {cohort_end}"
        )
    observation_start = days[0]
    observation_end = days[-1]

    ref = strategy_run_ref or StrategyRunRef(
        strategy_run_id=dataset.strategy_run_id,
        schema_version=dataset.schema_version,
        content_hash=dataset.content_hash(),
    )

    rows: list[SignalForwardReturn] = []
    for ordinal, signal in enumerate(dataset.signals):
        if signal.listing_id not in scope:
            continue
        if signal.signal_date < cohort_start or signal.signal_date > cohort_end:
            continue
        signal_id = f"{dataset.strategy_run_id}:{ordinal:06d}"
        reference_bar = research_clock.bar_store.get_bar(
            signal.listing_id, signal.signal_date
        )
        reference_index = index.get(signal.signal_date)
        reference_price = (
            q6(reference_bar.close) if reference_bar is not None else None
        )
        for horizon in cfg.horizons:
            if reference_bar is None or reference_price is None:
                rows.append(
                    SignalForwardReturn(
                        signal_id=signal_id,
                        listing_id=signal.listing_id,
                        signal_date=signal.signal_date,
                        signal_type=signal.action.value,
                        horizon_days=horizon,
                        status=STATUS_NO_REFERENCE,
                    )
                )
                continue
            assert reference_index is not None  # a bar exists, so the day is indexed
            target_index = reference_index + horizon
            if target_index >= len(days):
                rows.append(
                    SignalForwardReturn(
                        signal_id=signal_id,
                        listing_id=signal.listing_id,
                        signal_date=signal.signal_date,
                        signal_type=signal.action.value,
                        horizon_days=horizon,
                        status=STATUS_NOT_MATURED,
                        reference_date=signal.signal_date,
                        reference_price=reference_price,
                    )
                )
                continue
            observation_date = days[target_index]
            observation_bar = research_clock.bar_store.get_bar(
                signal.listing_id, observation_date
            )
            if observation_bar is None:
                rows.append(
                    SignalForwardReturn(
                        signal_id=signal_id,
                        listing_id=signal.listing_id,
                        signal_date=signal.signal_date,
                        signal_type=signal.action.value,
                        horizon_days=horizon,
                        status=STATUS_NO_BAR,
                        reference_date=signal.signal_date,
                        reference_price=reference_price,
                        observation_date=observation_date,
                    )
                )
                continue
            observation_price = q6(observation_bar.close)
            forward_return = q6(observation_price / reference_price - Decimal(1))
            rows.append(
                SignalForwardReturn(
                    signal_id=signal_id,
                    listing_id=signal.listing_id,
                    signal_date=signal.signal_date,
                    signal_type=signal.action.value,
                    horizon_days=horizon,
                    status=STATUS_OK,
                    reference_date=signal.signal_date,
                    reference_price=reference_price,
                    observation_date=observation_date,
                    observation_price=observation_price,
                    forward_return=forward_return,
                )
            )

    summaries = tuple(
        _summarize_horizon(
            rows,
            horizon,
            bootstrap_replicates=cfg.cluster_bootstrap_replicates,
            bootstrap_seed=cfg.cluster_bootstrap_seed,
        )
        for horizon in sorted(cfg.horizons)
    )
    return SignalEvaluationResult(
        evaluation_run_id=evaluation_run_id,
        strategy_run_ref=ref,
        config=cfg,
        start_date=cohort_start,
        end_date=cohort_end,
        observation_start_date=observation_start,
        observation_end_date=observation_end,
        universe_tag=scope.tag(),
        universe_size=len(scope),
        rows=tuple(rows),
        summaries=summaries,
        input_fingerprint=input_fingerprint,
    )


def _linear_quantile(values: Sequence[float], quantile: float) -> float | None:
    """Linear-interpolated sample quantile, matching the common type-7 rule."""
    if not values:
        return None
    if not 0.0 <= quantile <= 1.0:
        raise ValueError("quantile must be in [0, 1]")
    ordered = sorted(values)
    position = quantile * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _listing_cluster_bootstrap_mean_ci(
    returns_by_listing: dict[str, list[float]],
    *,
    replicates: int,
    seed: int,
) -> tuple[float | None, float | None, int]:
    """Percentile CI for the event-weighted mean, resampling listing clusters.

    Every bootstrap draw samples the same number of listings with replacement;
    all events for a sampled listing travel together, preserving within-listing
    event dependence. The reported point mean remains equal-weight per signal.
    """
    listing_ids = sorted(returns_by_listing)
    cluster_count = len(listing_ids)
    if replicates == 0 or cluster_count < 2:
        return None, None, cluster_count

    rng = random.Random(seed)
    bootstrap_means: list[float] = []
    for _ in range(replicates):
        sampled_ids = [listing_ids[rng.randrange(cluster_count)] for _ in range(cluster_count)]
        sampled_returns = [
            value
            for listing_id in sampled_ids
            for value in returns_by_listing[listing_id]
        ]
        if sampled_returns:
            bootstrap_means.append(sum(sampled_returns) / len(sampled_returns))

    if not bootstrap_means:
        return None, None, cluster_count
    return (
        _linear_quantile(bootstrap_means, 0.025),
        _linear_quantile(bootstrap_means, 0.975),
        cluster_count,
    )


def _summarize_horizon(
    rows: Sequence[SignalForwardReturn],
    horizon: int,
    *,
    bootstrap_replicates: int = 1000,
    bootstrap_seed: int = 42,
) -> HorizonSummary:
    """Per-signal statistics plus listing-cluster uncertainty intervals."""
    returns: list[Decimal] = []
    returns_by_listing: dict[str, list[float]] = {}
    exclusions: dict[str, int] = {}
    for row in rows:
        if row.horizon_days != horizon:
            continue
        if row.status == STATUS_OK and row.forward_return is not None:
            returns.append(row.forward_return)
            returns_by_listing.setdefault(row.listing_id, []).append(
                float(row.forward_return)
            )
        else:
            exclusions[row.status] = exclusions.get(row.status, 0) + 1

    excluded = sum(exclusions.values())
    if not returns:
        return HorizonSummary(
            horizon_days=horizon,
            sample_count=0,
            excluded_count=excluded,
            mean_return=None,
            median_return=None,
            win_rate=None,
            min_return=None,
            max_return=None,
            exclusions=exclusions,
            bootstrap_cluster_count=0,
            bootstrap_replicates=0,
        )
    total = sum(returns, Decimal("0"))
    mean = q6(total / Decimal(len(returns)))
    wins = sum(1 for value in returns if value > 0)
    float_returns = [float(value) for value in returns]
    ci_lower, ci_upper, cluster_count = _listing_cluster_bootstrap_mean_ci(
        returns_by_listing,
        replicates=bootstrap_replicates,
        seed=bootstrap_seed + horizon,
    )
    return HorizonSummary(
        horizon_days=horizon,
        sample_count=len(returns),
        excluded_count=excluded,
        mean_return=mean,
        median_return=q6(D(median(float_returns))),
        win_rate=q6(Decimal(wins) / Decimal(len(returns))),
        min_return=min(returns),
        max_return=max(returns),
        exclusions=exclusions,
        p10_return=q6(D(_linear_quantile(float_returns, 0.10))),
        p25_return=q6(D(_linear_quantile(float_returns, 0.25))),
        p75_return=q6(D(_linear_quantile(float_returns, 0.75))),
        p90_return=q6(D(_linear_quantile(float_returns, 0.90))),
        mean_ci_lower=None if ci_lower is None else q6(D(ci_lower)),
        mean_ci_upper=None if ci_upper is None else q6(D(ci_upper)),
        bootstrap_cluster_count=cluster_count,
        bootstrap_replicates=bootstrap_replicates if cluster_count >= 2 else 0,
    )


__all__ = [
    "DEFAULT_HORIZONS",
    "EvaluationConfig",
    "HorizonSummary",
    "PRICE_CONVENTION_HFQ",
    "REFERENCE_BASIS_DECISION_CLOSE",
    "STATUS_NO_BAR",
    "STATUS_NO_REFERENCE",
    "STATUS_NOT_MATURED",
    "STATUS_OK",
    "SignalEvaluationResult",
    "SignalForwardReturn",
    "evaluate_signal_dataset",
]
