"""Streaming CUSUM / BOCPD onset detection with cross-sectional Top-N ranking.

The formal zscore-topn plugin remains the unchanged group-A baseline. This
plugin owns detector arms B-H and consumes only the new causal Indicator
features. It emits ENTRY events only; it has no portfolio or exit semantics.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin  # noqa: F401
from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

from nooshare_core.strategy.experiments.change_point import (
    BocpdPoint,
    BocpdTracker,
    CusumPoint,
    CusumTracker,
)
from nooshare_core.strategy.theses.change_point_onset.params import ChangePointOnsetParams
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.thesis import DecisionBatch, Thesis, quantize_score

ACTIVITY_COLUMN = "turnover_log_robust_z"
RETURN_COLUMN = "residual_return_robust_z"
BASELINE_COLUMN = "close_zscore"


@dataclass
class _ListingState:
    activity_cusum: CusumTracker | None
    return_cusum: CusumTracker | None
    activity_bocpd: BocpdTracker | None
    return_bocpd: BocpdTracker | None
    last_activity_change: date | None = None
    last_activity_event_id: str | None = None
    last_emitted: date | None = None
    # A0 control: the listing's last ``verification_window_days`` own baseline
    # observations (None = traded day with a missing published feature).
    baseline_window: list[float | None] = field(default_factory=list)


@dataclass(frozen=True)
class _Candidate:
    listing_id: str
    score: float
    amount_value: float | None
    return_value: float | None
    baseline_value: float | None
    path: str
    detectors: str
    activity_lag: int | None = None
    event_id: str | None = None
    activity_event_id: str | None = None


def _percentile_ranks(values: dict[str, float]) -> dict[str, float]:
    """Descending average-rank percentiles with deterministic ties.

    The percentile is in [0, 1]. Tied observations receive their shared
    mid-rank; listing identity is not used to invent a statistical advantage.
    """
    if not values:
        return {}
    ordered = sorted(values.items(), key=lambda item: (-item[1], item[0]))
    result: dict[str, float] = {}
    count = len(ordered)
    index = 0
    while index < count:
        end = index + 1
        value = ordered[index][1]
        while end < count and ordered[end][1] == value:
            end += 1
        mid_rank = (index + end - 1) / 2.0
        percentile = 1.0 if count == 1 else 1.0 - mid_rank / (count - 1)
        for offset in range(index, end):
            result[ordered[offset][0]] = percentile
        index = end
    return result


def _positive_cusum(point: CusumPoint | None) -> bool:
    return point is not None and point.direction == "positive"


def _bocpd_alarm(point: BocpdPoint | None, threshold: float, current: float | None) -> bool:
    return (
        point is not None
        and current is not None
        and current > 0.0
        and point.change_probability is not None
        and point.change_probability >= threshold
    )


class ChangePointOnsetThesis(Thesis):
    """Stateful, event-driven onset ablation B-H.

    No-bar days do not call the trackers and therefore do not create a
    fabricated zero. A missing bar may reflect a suspension or a data gap;
    Strategy does not infer the cause. A tradable day with a missing published
    feature is passed as None and follows the detector's explicit reset policy.
    """

    NAME = "Change-Point Onset Ablations"
    PLUGIN_ID = "change-point-onset"
    PLUGIN_VERSION = "0.1.0"

    def __init__(
        self,
        strategy_run_id: str,
        params: ChangePointOnsetParams | None = None,
    ) -> None:
        super().__init__(strategy_run_id)
        self.params = params if params is not None else ChangePointOnsetParams()
        self._states: dict[str, _ListingState] = {}
        self._feature_status_counts: dict[str, dict[str, int]] = {
            ACTIVITY_COLUMN: {},
            RETURN_COLUMN: {},
            BASELINE_COLUMN: {},
        }
        self._emitted_signals = 0
        self._decision_days = 0
        self._activity_triggers = 0
        self._activity_confirmations = 0
        self._activity_events: dict[str, dict[str, object]] = {}
        self._candidate_events: dict[str, dict[str, object]] = {}
        self._last_decision_day: date | None = None

    def _event_id(self, event_type: str, listing_id: str, day: date) -> str:
        canonical = (
            f"{self.strategy_run_id}|{self.params.ablation}|"
            f"{event_type}|{listing_id}|{day.isoformat()}"
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _new_state(self) -> _ListingState:
        mode = self.params.ablation
        uses_activity_cusum = mode in ("C", "E", "H")
        uses_return_cusum = mode in ("B", "D", "E", "G", "H")
        uses_activity_bocpd = mode in ("G", "H")
        uses_return_bocpd = mode in ("F", "H")
        return _ListingState(
            activity_cusum=(
                CusumTracker(
                    allowance=self.params.cusum_allowance,
                    threshold=self.params.cusum_threshold,
                    missing_policy="reset",
                    reset_after_alarm=True,
                )
                if uses_activity_cusum
                else None
            ),
            return_cusum=(
                CusumTracker(
                    allowance=self.params.cusum_allowance,
                    threshold=self.params.cusum_threshold,
                    missing_policy="reset",
                    reset_after_alarm=True,
                )
                if uses_return_cusum
                else None
            ),
            activity_bocpd=(
                BocpdTracker(
                    hazard=self.params.bocpd_hazard,
                    max_run_length=self.params.bocpd_max_run_length,
                    missing_policy="reset",
                )
                if uses_activity_bocpd
                else None
            ),
            return_bocpd=(
                BocpdTracker(
                    hazard=self.params.bocpd_hazard,
                    max_run_length=self.params.bocpd_max_run_length,
                    missing_policy="reset",
                )
                if uses_return_bocpd
                else None
            ),
        )

    def generate_decision(self, context: ThesisContext) -> DecisionBatch:
        day = context.as_of_date
        if self._last_decision_day is not None and day <= self._last_decision_day:
            raise ValueError(
                f"change-point thesis days must be strictly increasing: "
                f"{day} after {self._last_decision_day}"
            )
        self._last_decision_day = day
        self._decision_days += 1

        tradable = sorted(context.tradable_listings())
        observed: dict[str, tuple[float | None, float | None, float | None]] = {}
        activity_rank_input: dict[str, float] = {}
        return_rank_input: dict[str, float] = {}
        for listing_id in tradable:
            amount_value = (
                context.feature(listing_id, ACTIVITY_COLUMN)
                if self.params.needs_activity
                else None
            )
            return_value = (
                context.feature(listing_id, RETURN_COLUMN)
                if self.params.needs_return
                else None
            )
            baseline_value = (
                context.feature(listing_id, BASELINE_COLUMN)
                if self.params.needs_zscore
                else None
            )
            if self.params.needs_activity:
                self._record_feature_status(
                    ACTIVITY_COLUMN,
                    context.feature_status(listing_id, ACTIVITY_COLUMN),
                )
            if self.params.needs_return:
                self._record_feature_status(
                    RETURN_COLUMN,
                    context.feature_status(listing_id, RETURN_COLUMN),
                )
            if self.params.needs_zscore:
                self._record_feature_status(
                    BASELINE_COLUMN,
                    context.feature_status(listing_id, BASELINE_COLUMN),
                )
            observed[listing_id] = (
                amount_value,
                return_value,
                baseline_value,
            )
            if amount_value is not None:
                activity_rank_input[listing_id] = amount_value
            if return_value is not None:
                return_rank_input[listing_id] = return_value

        amount_percentiles = _percentile_ranks(activity_rank_input)
        return_percentiles = _percentile_ranks(return_rank_input)
        rank_scores: dict[str, float] = {}
        mode = self.params.ablation
        for listing_id, (amount_value, return_value, baseline_value) in observed.items():
            if mode == "A":
                if (
                    baseline_value is not None
                    and baseline_value > self.params.baseline_threshold
                ):
                    rank_scores[listing_id] = baseline_value
            elif mode in ("D", "F"):
                rank_value = return_percentiles.get(listing_id)
                if rank_value is not None:
                    rank_scores[listing_id] = rank_value
            elif mode in ("E", "G", "H"):
                amount_pct = amount_percentiles.get(listing_id)
                return_pct = return_percentiles.get(listing_id)
                if amount_pct is not None and return_pct is not None:
                    rank_scores[listing_id] = (
                        self.params.activity_weight * amount_pct
                        + self.params.return_weight * return_pct
                    )

        ranked_pool = sorted(
            rank_scores.items(), key=lambda item: (-item[1], item[0])
        )
        preselected = ranked_pool[: self.params.top_n] if self.params.needs_topn else []
        preselected_ids = {listing_id for listing_id, _ in preselected}
        gate_before_detector = (
            self.params.needs_topn
            and self.params.candidate_order == "rank_then_detect"
        )

        raw_candidates: list[_Candidate] = []
        for listing_id in tradable:
            state = self._states.get(listing_id)
            if state is None:
                state = self._new_state()
                self._states[listing_id] = state

            if gate_before_detector and listing_id not in preselected_ids:
                # Strict rank-then-detect: an out-of-pool listing does not
                # accumulate a hidden detector state. Preserve its cooldown,
                # but reset all change-point evidence before it can re-enter.
                pending_event = (
                    None if state.last_activity_event_id is None
                    else self._activity_events.get(state.last_activity_event_id)
                )
                if pending_event is not None and pending_event.get("status") == "PENDING":
                    pending_event["status"] = "RESET_BY_RANK_GATE"
                    pending_event["terminal_date"] = day.isoformat()
                last_emitted = state.last_emitted
                state = self._new_state()
                state.last_emitted = last_emitted
                self._states[listing_id] = state
                continue

            amount_value, return_value, baseline_value = observed[listing_id]
            activity_cusum_point = (
                state.activity_cusum.update(amount_value)
                if state.activity_cusum is not None
                else None
            )
            return_cusum_point = (
                state.return_cusum.update(return_value)
                if state.return_cusum is not None
                else None
            )
            activity_bocpd_point = (
                state.activity_bocpd.update(amount_value)
                if state.activity_bocpd is not None
                else None
            )
            return_bocpd_point = (
                state.return_bocpd.update(return_value)
                if state.return_bocpd is not None
                else None
            )

            activity_cusum_alarm = _positive_cusum(activity_cusum_point)
            activity_bocpd_alarm = _bocpd_alarm(
                activity_bocpd_point,
                self.params.bocpd_probability_threshold,
                amount_value,
            )
            return_cusum_alarm = _positive_cusum(return_cusum_point)
            return_bocpd_alarm = _bocpd_alarm(
                return_bocpd_point,
                self.params.bocpd_probability_threshold,
                return_value,
            )

            if mode in ("E", "G", "H"):
                previous_event = (
                    self._activity_events.get(state.last_activity_event_id)
                    if state.last_activity_event_id is not None
                    else None
                )
                if (
                    previous_event is not None
                    and previous_event.get("status") == "PENDING"
                    and state.last_activity_change is not None
                    and context.trading_days_since(state.last_activity_change)
                    > self.params.confirmation_window_days
                ):
                    previous_event["status"] = "UNCONFIRMED_EXPIRED"
                    previous_event["terminal_date"] = day.isoformat()

                activity_alarm = (
                    activity_cusum_alarm
                    if mode == "E"
                    else activity_bocpd_alarm
                    if mode == "G"
                    else activity_cusum_alarm and activity_bocpd_alarm
                )
                if activity_alarm:
                    if previous_event is not None and previous_event.get("status") == "PENDING":
                        previous_event["status"] = "SUPERSEDED_BY_NEW_TRIGGER"
                        previous_event["terminal_date"] = day.isoformat()
                    event_id = self._event_id("ACTIVITY_TRIGGER", listing_id, day)
                    detector = (
                        "CUSUM" if mode == "E"
                        else "BOCPD" if mode == "G"
                        else "CUSUM_AND_BOCPD"
                    )
                    self._activity_events[event_id] = {
                        "event_id": event_id,
                        "event_type": "ACTIVITY_TRIGGER",
                        "strategy_family": self.PLUGIN_ID,
                        "arm": mode,
                        "listing_id": listing_id,
                        "event_date": day.isoformat(),
                        "detector": detector,
                        "activity_value": amount_value,
                        "status": "PENDING",
                        "terminal_date": None,
                        "confirmation_date": None,
                        "confirmation_lag_days": None,
                    }
                    state.last_activity_change = day
                    state.last_activity_event_id = event_id
                    self._activity_triggers += 1

            path = "direct"
            detector_reason = ""
            activity_lag: int | None = None
            is_candidate = False
            candidate_score: float | None = None

            if mode == "A":
                if self.params.verification_window_days > 0:
                    state.baseline_window.append(baseline_value)
                    if len(state.baseline_window) > self.params.verification_window_days:
                        del state.baseline_window[0]
                    is_candidate = len(state.baseline_window) == (
                        self.params.verification_window_days
                    ) and all(
                        value is not None and value > self.params.baseline_threshold
                        for value in state.baseline_window
                    )
                else:
                    is_candidate = (
                        baseline_value is not None
                        and baseline_value > self.params.baseline_threshold
                    )
                candidate_score = baseline_value
                detector_reason = "frozen_close_zscore_topn_baseline"
                path = "zscore_baseline"
            elif mode == "B":
                is_candidate = return_cusum_alarm
                candidate_score = return_value
                detector_reason = "cusum_return"
            elif mode == "C":
                is_candidate = activity_cusum_alarm
                candidate_score = amount_value
                detector_reason = "cusum_activity_only"
                path = "activity_only"
            elif mode == "D":
                is_candidate = return_cusum_alarm
                detector_reason = "cusum_return_topn"
            elif mode == "E":
                in_confirmation_window = self._activity_confirmed(state, context)
                is_candidate = return_cusum_alarm and in_confirmation_window
                if is_candidate:
                    path = (
                        "synchronous"
                        if state.last_activity_change == day
                        else "activity_lead"
                    )
                detector_reason = "cusum_activity_then_cusum_return"
                activity_lag = (
                    context.trading_days_since(state.last_activity_change)
                    if is_candidate
                    else None
                )
            elif mode == "F":
                is_candidate = return_bocpd_alarm
                detector_reason = "bocpd_return_positive"
            elif mode == "G":
                in_confirmation_window = self._activity_confirmed(state, context)
                is_candidate = return_cusum_alarm and in_confirmation_window
                if is_candidate:
                    path = (
                        "synchronous"
                        if state.last_activity_change == day
                        else "activity_lead"
                    )
                detector_reason = "bocpd_activity_then_cusum_return"
                activity_lag = (
                    context.trading_days_since(state.last_activity_change)
                    if is_candidate
                    else None
                )
            elif mode == "H":
                in_confirmation_window = self._activity_confirmed(state, context)
                is_candidate = (
                    return_cusum_alarm
                    and return_bocpd_alarm
                    and in_confirmation_window
                )
                if is_candidate:
                    path = (
                        "synchronous"
                        if state.last_activity_change == day
                        else "activity_lead"
                    )
                detector_reason = "cusum_bocpd_dual_channel"
                activity_lag = (
                    context.trading_days_since(state.last_activity_change)
                    if is_candidate
                    else None
                )
            else:
                raise ValueError(f"unsupported ablation {mode!r}")

            if not is_candidate:
                continue
            if mode in ("E", "G", "H"):
                self._activity_confirmations += 1
            if candidate_score is None:
                candidate_score = rank_scores.get(listing_id)
            if candidate_score is None:
                candidate_score = (
                    return_value if return_value is not None else amount_value
                )
            if candidate_score is None:
                continue
            event_id = self._event_id("DETECTOR_CANDIDATE", listing_id, day)
            activity_event_id = (
                state.last_activity_event_id if mode in ("E", "G", "H") else None
            )
            self._candidate_events[event_id] = {
                "event_id": event_id,
                "event_type": "DETECTOR_CANDIDATE",
                "strategy_family": self.PLUGIN_ID,
                "arm": mode,
                "listing_id": listing_id,
                "event_date": day.isoformat(),
                "detector": detector_reason,
                "path": path,
                "score": float(candidate_score),
                "activity_value": amount_value,
                "return_value": return_value,
                "baseline_value": baseline_value,
                "activity_event_id": activity_event_id,
                "status": "DETECTED",
                "selection_status": "PENDING",
                "signal_emitted": False,
                "signal_date": None,
            }
            if activity_event_id is not None:
                activity_event = self._activity_events.get(activity_event_id)
                if activity_event is not None and activity_event.get("status") == "PENDING":
                    activity_event["status"] = "PRICE_CONFIRMED"
                    activity_event["confirmation_date"] = day.isoformat()
                    activity_event["confirmation_lag_days"] = activity_lag
                    activity_event["terminal_date"] = day.isoformat()
            raw_candidates.append(
                _Candidate(
                    listing_id=listing_id,
                    score=float(candidate_score),
                    amount_value=amount_value,
                    return_value=return_value,
                    baseline_value=baseline_value,
                    path=path,
                    detectors=detector_reason,
                    activity_lag=activity_lag,
                    event_id=event_id,
                    activity_event_id=activity_event_id,
                )
            )

        all_raw_candidates = tuple(raw_candidates)
        if self.params.needs_topn:
            if gate_before_detector:
                selected_ids = preselected_ids
                selected = [
                    _Candidate(
                        listing_id=listing_id,
                        score=rank_score,
                        amount_value=observed[listing_id][0],
                        return_value=observed[listing_id][1],
                        baseline_value=observed[listing_id][2],
                        path="preselection_gate",
                        detectors="rank_then_detect",
                        activity_lag=None,
                    )
                    for listing_id, rank_score in preselected
                ]
                signals_by_id = {item.listing_id: item for item in raw_candidates}
                event_candidates = [
                    signals_by_id[listing_id]
                    for listing_id in selected_ids
                    if listing_id in signals_by_id
                ]
            else:
                scored: list[_Candidate] = []
                for candidate in raw_candidates:
                    rank_score = rank_scores.get(candidate.listing_id)
                    if rank_score is None:
                        continue
                    scored.append(
                        _Candidate(
                            listing_id=candidate.listing_id,
                            score=float(rank_score),
                            amount_value=candidate.amount_value,
                            return_value=candidate.return_value,
                            baseline_value=candidate.baseline_value,
                            path=candidate.path,
                            detectors=candidate.detectors,
                            activity_lag=candidate.activity_lag,
                            event_id=candidate.event_id,
                            activity_event_id=candidate.activity_event_id,
                        )
                    )
                scored.sort(key=lambda item: (-item.score, item.listing_id))
                selected = scored[: self.params.top_n]
                event_candidates = selected
        else:
            raw_candidates.sort(key=lambda item: (-item.score, item.listing_id))
            if self.params.candidate_cap > 0:
                raw_candidates = raw_candidates[: self.params.candidate_cap]
            selected = raw_candidates
            event_candidates = raw_candidates

        selected_event_ids = {
            item.event_id for item in event_candidates if item.event_id is not None
        }
        for item in all_raw_candidates:
            if item.event_id is None:
                continue
            record = self._candidate_events[item.event_id]
            if item.event_id in selected_event_ids:
                record["selection_status"] = "SELECTED"
            elif self.params.needs_topn:
                record["selection_status"] = "NOT_SELECTED_TOP_N"
                record["status"] = "NOT_SELECTED_TOP_N"
            else:
                record["selection_status"] = "NOT_SELECTED_CANDIDATE_CAP"
                record["status"] = "NOT_SELECTED_CANDIDATE_CAP"

        # Every arm publishes the day's target set, not only Top-N arms. An
        # uncapped detector arm's selected candidates ARE that day's target set:
        # the publication contract accepts an ENTRY only for a name in the
        # target set, so B / C / *_cap10 were refused publication without this
        # snapshot. The Top-N branches are unchanged.
        selections = tuple(
            Selection(
                signal_date=day,
                listing_id=item.listing_id,
                rank=rank,
                score=quantize_score(item.score),
            )
            for rank, item in enumerate(selected, start=1)
        )

        signals: list[Signal] = []
        for rank, item in enumerate(event_candidates, start=1):
            state = self._states[item.listing_id]
            if state.last_emitted is not None:
                elapsed = context.trading_days_since(state.last_emitted)
                if elapsed <= self.params.cooldown_days:
                    if item.event_id is not None:
                        self._candidate_events[item.event_id]["status"] = "BLOCKED_COOLDOWN"
                    continue
            
            # Filter out consecutive limit-up stocks to avoid chasing
            if self._is_consecutive_limit_up(
                context, item.listing_id, self.params.max_consecutive_limit_up_days
            ):
                if item.event_id is not None:
                    self._candidate_events[item.event_id]["status"] = "BLOCKED_LIMIT_UP"
                continue
            reason = (
                f"change_point_onset:{self.params.ablation}:"
                f"{item.detectors}:order={self.params.candidate_order}:"
                f"path={item.path}:rank={rank}:"
                + (f"activity_lag={item.activity_lag}:" if item.activity_lag is not None else "")
                + f"activity_z={self._format(item.amount_value)}:"
                f"residual_z={self._format(item.return_value)}:"
                f"baseline_z={self._format(item.baseline_value)}"
            )
            signals.append(
                Signal(
                    strategy_run_id=self.strategy_run_id,
                    listing_id=item.listing_id,
                    signal_date=day,
                    action=SignalAction.ENTRY,
                    score=quantize_score(item.score),
                    reason=reason,
                )
            )
            state.last_emitted = day
            if item.event_id is not None:
                record = self._candidate_events[item.event_id]
                record["status"] = "EMITTED"
                record["signal_emitted"] = True
                record["signal_date"] = day.isoformat()
            self._emitted_signals += 1

        return DecisionBatch(selections=selections, signals=tuple(signals))

    def generate_signals(self, context: ThesisContext) -> tuple[Signal, ...]:
        """Legacy Protocol adapter; GenerateSignalRun uses generate_decision."""
        return self.generate_decision(context).signals

    def _activity_confirmed(self, state: _ListingState, context: ThesisContext) -> bool:
        if state.last_activity_change is None:
            return False
        elapsed = context.trading_days_since(state.last_activity_change)
        return 0 <= elapsed <= self.params.confirmation_window_days

    def _record_feature_status(self, column: str, status: str) -> None:
        counts = self._feature_status_counts[column]
        counts[status] = counts.get(status, 0) + 1

    @staticmethod
    def _format(value: float | None) -> str:
        return "missing" if value is None else f"{value:.4f}"

    def _is_consecutive_limit_up(
        self, context: ThesisContext, listing_id: str, days: int
    ) -> bool:
        """Check if a listing had consecutive limit-up days.
        
        Returns True if the listing hit limit-up for the last  consecutive
        trading days (based on close price changes >= 9.8%).
        """
        if days <= 0:
            return False
        
        # Need days+1 prices to compute days returns
        bars = context.get_bars(listing_id, lookback=days + 1)
        if len(bars) < days + 1:
            return False
        
        # Check the last  returns
        limit_up_threshold = 0.098  # 9.8% to account for rounding
        for i in range(len(bars) - days, len(bars)):
            prev_close = float(bars[i - 1].close)
            curr_close = float(bars[i].close)
            if prev_close <= 0:
                return False
            daily_return = (curr_close - prev_close) / prev_close
            if daily_return < limit_up_threshold:
                return False
        
        return True

    def state_snapshot(self) -> dict[str, object]:
        """Compact deterministic detector-state evidence, not a restorable checkpoint."""
        status_counts = {
            column: dict(sorted(counts.items()))
            for column, counts in sorted(self._feature_status_counts.items())
            if counts
        }
        # Hash the complete internal detector state, not just a compact
        # presentation summary. This remains non-restorable evidence, but two
        # different BOCPD posterior vectors cannot accidentally share a digest
        # merely because size / argmax / change probability happen to match.
        digest = hashlib.sha256()
        for listing_id, state in sorted(self._states.items()):
            canonical_row = {
                "listing_id": listing_id,
                "last_activity_change": (
                    None
                    if state.last_activity_change is None
                    else state.last_activity_change.isoformat()
                ),
                "last_emitted": (
                    None if state.last_emitted is None else state.last_emitted.isoformat()
                ),
                "activity_cusum": self._cusum_state(state.activity_cusum),
                "return_cusum": self._cusum_state(state.return_cusum),
                "activity_bocpd": self._bocpd_digest_state(state.activity_bocpd),
                "return_bocpd": self._bocpd_digest_state(state.return_bocpd),
            }
            encoded = json.dumps(
                canonical_row, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        status_encoded = json.dumps(
            status_counts, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        digest.update(len(status_encoded).to_bytes(8, "big"))
        digest.update(status_encoded)
        for event in self._activity_events.values():
            if event.get("status") == "PENDING":
                event["status"] = "PENDING_AT_RUN_END"
                event["terminal_date"] = (
                    None
                    if self._last_decision_day is None
                    else self._last_decision_day.isoformat()
                )
        event_evidence = {
            "schema_version": "cpo-event-evidence-v1",
            "strategy_family": self.PLUGIN_ID,
            "arm": self.params.ablation,
            "activity_triggers": sorted(
                self._activity_events.values(),
                key=lambda item: (item["event_date"], item["listing_id"], item["event_id"]),
            ),
            "candidate_events": sorted(
                self._candidate_events.values(),
                key=lambda item: (item["event_date"], item["listing_id"], item["event_id"]),
            ),
        }
        return {
            "state_version": "change-point-onset-v1",
            "ablation": self.params.ablation,
            "decision_days": self._decision_days,
            "listing_count": len(self._states),
            "emitted_signal_count": self._emitted_signals,
            "activity_trigger_count": self._activity_triggers,
            "activity_confirmation_count": self._activity_confirmations,
            "feature_status_counts": status_counts,
            "event_evidence": event_evidence,
            "last_decision_day": (
                None
                if self._last_decision_day is None
                else self._last_decision_day.isoformat()
            ),
            "detector_state_sha256": digest.hexdigest(),
            "restorable": False,
        }

    @staticmethod
    def _cusum_state(tracker: CusumTracker | None) -> dict[str, object] | None:
        if tracker is None:
            return None
        return {
            "index": tracker.index,
            "positive": tracker.positive,
            "negative": tracker.negative,
        }

    @staticmethod
    def _bocpd_state(tracker: BocpdTracker | None) -> dict[str, object] | None:
        if tracker is None or tracker.probabilities is None:
            return None
        return {
            "index": tracker.index,
            "posterior_size": int(tracker.probabilities.size),
            "change_probability": float(tracker.probabilities[0]),
            "most_likely_run_length": int(tracker.probabilities.argmax()),
        }

    @staticmethod
    def _bocpd_digest_state(tracker: BocpdTracker | None) -> dict[str, object] | None:
        if tracker is None:
            return None
        if tracker.probabilities is None:
            return {"index": tracker.index, "initialized": False}
        return {
            "index": tracker.index,
            "initialized": True,
            "probabilities": tracker.probabilities.tolist(),
            "means": None if tracker.means is None else tracker.means.tolist(),
            "strengths": (
                None if tracker.strengths is None else tracker.strengths.tolist()
            ),
            "shapes": None if tracker.shapes is None else tracker.shapes.tolist(),
            "scales": None if tracker.scales is None else tracker.scales.tolist(),
        }


__all__ = [
    "ACTIVITY_COLUMN",
    "BASELINE_COLUMN",
    "RETURN_COLUMN",
    "ChangePointOnsetThesis",
    "_percentile_ranks",
]
