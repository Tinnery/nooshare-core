"""Signal Evaluation Task — research-only forward returns over a Signal Dataset.

Task layer (CLI → Task → Unit). This mode is deliberately separate from
``run_portfolio_backtest``:

  * it consumes an already published, immutable Signal Dataset;
  * it creates no account, no cash, no orders, no fills, no equity;
  * it publishes under its own ``evaluation_run_id``, never a ``backtest_run_id``;
  * unsupported claims stay unsupported: costs, capacity and funding constraints
    cannot be validated without quantities, so they are not reported at all.

The observation window is loaded past the last signal date so that horizons can
mature on real data. Anything still beyond the loaded window is reported as
NOT_MATURED rather than being treated as zero or dropped.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta

from nooshare_core.backtest.historical_runtime.api import open_multi_session
from nooshare_core.backtest.historical_runtime.cpo_event_evaluation import (
    evaluate_strategy_event_evidence,
    strategy_event_dates,
)
from nooshare_core.backtest.historical_runtime.evaluation_store import (
    publish_signal_evaluation,
)
from nooshare_core.backtest.historical_runtime.market_loader import (
    SOURCE_HFQ,
    load_multi_clock,
)
from nooshare_core.backtest.historical_runtime.pg import (
    PgSignalDatasetReader,
    StrategyRunEventEvidence,
)
from nooshare_core.backtest.historical_runtime.signal_evaluation import (
    DEFAULT_HORIZONS,
    EvaluationConfig,
    HorizonSummary,
    SignalEvaluationResult,
    evaluate_signal_dataset,
)
from nooshare_core.backtest.historical_runtime.signal_quality import (
    SignalQualityReport,
    evaluate_cross_sectional_signal_quality,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.tasks.run_portfolio_backtest import PreflightErrorLocal

# Calendar days loaded past the last signal so horizons can mature on real data.
# Trading days are roughly 2/3 of calendar days; the extra slack covers holidays.
OBSERVATION_SLACK_DAYS = 20


@dataclass(frozen=True)
class SignalEvaluationOutcome:
    """Everything a caller needs to report one published evaluation."""

    evaluation_run_id: str
    strategy_run_id: str
    dataset_content_hash: str
    publication: str  # published | duplicate
    result_content_hash: str
    result: SignalEvaluationResult
    signal_quality: SignalQualityReport

    @property
    def summaries(self) -> tuple[HorizonSummary, ...]:
        return self.result.summaries

    def summary(self) -> str:
        lines = [
            f"evaluation_run_id: {self.evaluation_run_id}",
            f"strategy_run_id: {self.strategy_run_id}",
            f"dataset_content_hash: {self.dataset_content_hash}",
            f"publication: {self.publication}",
            f"price_convention: {self.result.config.price_convention}",
            f"reference_basis: {self.result.config.reference_basis}",
            f"universe: size={self.result.universe_size} tag={self.result.universe_tag}",
            f"cohort_window: {self.result.cohort_start_date} .. {self.result.cohort_end_date}",
            f"observation_window: {self.result.observation_start_date} .. "
            f"{self.result.observation_end_date}",
            f"signals={self.result.signal_count} rows={self.result.row_count} "
            f"replayability={self.result.replayability}",
        ]
        if self.result.event_evaluation is not None:
            event_result = self.result.event_evaluation
            lines.append(
                "CPO events="
                + str(event_result.get("event_count", 0))
                + " sha256="
                + str(event_result.get("source", {}).get("event_evidence_sha256", "unknown"))
            )
            for item in event_result.get("horizon_summaries", []):
                lines.append(
                    f"  event={item['event_type']} h={item['horizon_days']}d "
                    f"denominator={item['event_count']} samples={item['sample_count']} "
                    f"excluded={item['excluded_count']} mean={item['mean_return']} "
                    f"win_rate={item['win_rate']}"
                )
        for item in self.result.summaries:
            if item.sample_count == 0:
                lines.append(
                    f"  h={item.horizon_days:>3}d  samples=0  excluded={item.excluded_count} "
                    f"{item.exclusions}  (no statistic: nothing observed)"
                )
            else:
                lines.append(
                    f"  h={item.horizon_days:>3}d  samples={item.sample_count} "
                    f"excluded={item.excluded_count}  mean={item.mean_return} "
                    f"median={item.median_return} win_rate={item.win_rate} "
                    f"min={item.min_return} max={item.max_return}"
                )
        for item in self.signal_quality.summaries:
            lines.append(
                f"  signal_quality h={item.horizon_days:>3}d "
                f"candidates={item.candidate_count} scored={item.scored_pair_count} "
                f"no_score={item.no_score_count} no_observation={item.no_observation_count} "
                f"eligible_days={item.eligible_day_count} "
                f"small_cross_section_days={item.excluded_small_cross_section_day_count} "
                f"rank_ic={item.mean_daily_rank_ic} rank_ic_ir={item.rank_ic_ir} "
                f"positive_ic_days={item.positive_rank_ic_rate} "
                f"top_bottom_spread={item.mean_top_bottom_spread}"
            )
        lines.append(
            "note: signal quality is cross-sectional research evidence, not account PnL; "
            "forward returns imply no costs, capacity or funding constraint"
        )
        return "\n".join(lines)


def _source_window(
    event_source: StrategyRunEventEvidence | None, field: str
) -> tuple[date, date] | None:
    if event_source is None:
        return None
    raw = event_source.event_evidence.get(field)
    if not isinstance(raw, dict):
        return None
    start_raw = raw.get("start_date")
    end_raw = raw.get("end_date")
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return None
    try:
        return date.fromisoformat(start_raw), date.fromisoformat(end_raw)
    except ValueError:
        return None


def evaluate_signal_run(
    db_url: str,
    strategy_run_id: str,
    *,
    evaluation_run_id: str,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
    listing_ids: tuple[str, ...] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    source_product: str = SOURCE_HFQ,
) -> SignalEvaluationOutcome:
    """Evaluate a published Signal Dataset and publish the evaluation run.

    The evaluation Universe never absorbs event-only listings. An explicit
    ``listing_ids`` narrows the study; otherwise a StrategyRun's frozen Universe
    membership manifest is used per event date (fail closed when unavailable).
    """
    reader = PgSignalDatasetReader(db_url)
    strategy_run_ref = reader.read_strategy_run_ref(strategy_run_id)
    dataset = reader.read(strategy_run_id)  # Preflight: id / schema / count / hash
    event_source = reader.read_strategy_run_event_evidence(strategy_run_id)

    event_dates = (
        strategy_event_dates(event_source.plugin_id, event_source.event_evidence)
        if event_source is not None
        else ()
    )
    cohort_dates = [signal.signal_date for signal in dataset.signals]
    cohort_dates.extend(event_dates)
    source_cohort = _source_window(event_source, "cohort_window")
    if start_date is not None:
        eval_start = start_date
    elif source_cohort is not None:
        eval_start = source_cohort[0]
    elif cohort_dates:
        eval_start = min(cohort_dates)
    else:
        raise PreflightErrorLocal(
            f"strategy_run {strategy_run_id!r} has no Signal or CPO event dates; "
            "provide an explicit cohort window to evaluate an empty run"
        )
    if end_date is not None:
        eval_end = end_date
    elif source_cohort is not None:
        eval_end = source_cohort[1]
    elif cohort_dates:
        eval_end = max(cohort_dates)
    else:
        raise PreflightErrorLocal(
            f"strategy_run {strategy_run_id!r} has no Signal or CPO event dates; "
            "provide an explicit cohort window to evaluate an empty run"
        )
    if eval_start > eval_end:
        raise PreflightErrorLocal("evaluation cohort start date is after end date")

    explicit_listing_ids = (
        None if listing_ids is None else tuple(sorted(set(listing_ids)))
    )
    if explicit_listing_ids is not None and not explicit_listing_ids:
        raise PreflightErrorLocal("evaluation listing_ids must be non-empty")
    frozen_listing_ids = (
        () if event_source is None else tuple(event_source.universe_listing_ids)
    )
    has_frozen_membership = event_source is not None and (
        event_source.universe_dataset_id is not None or bool(frozen_listing_ids)
    )
    if explicit_listing_ids is not None:
        selected_listing_ids = explicit_listing_ids
    elif event_source is not None:
        if not has_frozen_membership or not frozen_listing_ids:
            raise PreflightErrorLocal(
                f"strategy_run {strategy_run_id!r} CPO event evidence has no frozen "
                "Universe membership manifest; pass an explicit listing_ids Universe "
                "or fail closed"
            )
        selected_listing_ids = frozen_listing_ids
    else:
        selected_listing_ids = tuple(sorted(set(dataset.listing_ids())))
    if not selected_listing_ids:
        raise PreflightErrorLocal(
            f"strategy_run {strategy_run_id!r} has no listing universe for market evaluation"
        )
    universe = Universe.of(selected_listing_ids)
    explicit_set = (
        None if explicit_listing_ids is None else frozenset(explicit_listing_ids)
    )

    event_universe_contains: Callable[[str, date], bool] | None = None
    if event_source is not None:
        if has_frozen_membership:
            frozen_membership = event_source

            def event_universe_contains(listing_id: str, day: date) -> bool:
                if explicit_set is not None and listing_id not in explicit_set:
                    return False
                return frozen_membership.universe_contains(listing_id, day)
        else:
            assert explicit_set is not None

            def event_universe_contains(listing_id: str, day: date) -> bool:
                return listing_id in explicit_set

    load_end = eval_end + timedelta(
        days=max(horizons) * 2 + OBSERVATION_SLACK_DAYS
    )
    driven_window = _source_window(event_source, "driven_window")
    calendar_kwargs = (
        {"calendar_start": driven_window[0]} if driven_window is not None else {}
    )
    research_clock = load_multi_clock(
        db_url, universe, eval_start, load_end, source_product, **calendar_kwargs
    )
    session = open_multi_session(
        research_clock, universe, eval_start, load_end, source_product, **calendar_kwargs
    )
    try:
        fingerprint = session.input_fingerprint()
    except ValueError:
        fingerprint = None  # no market input in range: omitted, never fabricated

    result = evaluate_signal_dataset(
        dataset,
        research_clock,
        evaluation_run_id=evaluation_run_id,
        config=EvaluationConfig(horizons=tuple(horizons)),
        universe=universe,
        strategy_run_ref=strategy_run_ref,
        start_date=eval_start,
        end_date=eval_end,
        input_fingerprint=fingerprint,
    )
    if event_source is not None:
        event_evaluation = evaluate_strategy_event_evidence(
            strategy_run_id=strategy_run_id,
            plugin_id=event_source.plugin_id,
            plugin_version=event_source.plugin_version,
            event_evidence=event_source.event_evidence,
            strategy_input_fingerprints=list(event_source.input_fingerprints),
            research_clock=research_clock,
            universe=universe,
            horizons=tuple(horizons),
            cohort_start_date=eval_start,
            cohort_end_date=eval_end,
            event_universe_contains=event_universe_contains,
        )
        result = replace(result, event_evaluation=event_evaluation)
    signal_quality = evaluate_cross_sectional_signal_quality(dataset, result.rows)
    publication = publish_signal_evaluation(db_url, result)
    return SignalEvaluationOutcome(
        evaluation_run_id=evaluation_run_id,
        strategy_run_id=strategy_run_id,
        dataset_content_hash=dataset.content_hash(),
        publication=publication.outcome,
        result_content_hash=publication.result_content_hash,
        result=result,
        signal_quality=signal_quality,
    )


__all__ = [
    "OBSERVATION_SLACK_DAYS",
    "SignalEvaluationOutcome",
    "evaluate_signal_run",
]
