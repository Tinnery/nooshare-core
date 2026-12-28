"""Validated parameters for the change-point onset ablation study."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from nooshare_core.strategy.infrastructure.feature_reader import (
    CHANGE_POINT_PRODUCT,
    ZSCORE_PRODUCT,
    FeatureRequest,
    FeatureRequestSet,
)

if TYPE_CHECKING:
    from nooshare_core.backtest.historical_runtime.universe import Universe

Ablation = Literal["A", "B", "C", "D", "E", "F", "G", "H"]
CandidateOrder = Literal["detect_then_rank", "rank_then_detect"]


@dataclass(frozen=True)
class ChangePointOnsetParams:
    """One preregisterable ablation configuration.

    Group A is the event-type formal close_zscore Top-N baseline (single-day
    threshold, no position or exit semantics); it is not a reproduction of the
    legacy zscore-topn plugin. ``verification_window_days > 0`` turns A into the
    A0 control: the legacy persistence rule (the listing's last N own
    observations must all exceed the threshold). This plugin implements
    detector arms B-H; ``candidate_cap`` adds a capacity-matched sensitivity
    variant for the uncapped arms B and C.
    """

    schema_version: ClassVar[str] = "1"

    ablation: Ablation = "E"
    candidate_order: CandidateOrder = "detect_then_rank"
    baseline_period: int = 20
    baseline_threshold: float = 2.0
    cusum_allowance: float = 0.5
    cusum_threshold: float = 5.0
    bocpd_hazard: float = 1.0 / 250.0
    bocpd_max_run_length: int = 250
    bocpd_probability_threshold: float = 0.01612
    top_n: int = 10
    candidate_cap: int = 0
    verification_window_days: int = 0
    confirmation_window_days: int = 20
    cooldown_days: int = 40
    activity_weight: float = 0.5
    return_weight: float = 0.5
    max_consecutive_limit_up_days: int = 2

    def __post_init__(self) -> None:
        if self.ablation not in ("A", "B", "C", "D", "E", "F", "G", "H"):
            raise ValueError("ablation must be one of A, B, C, D, E, F, G, H")
        if self.candidate_order not in ("detect_then_rank", "rank_then_detect"):
            raise ValueError("candidate_order must be detect_then_rank or rank_then_detect")
        for name, value in (
            ("baseline_threshold", self.baseline_threshold),
            ("cusum_allowance", self.cusum_allowance),
            ("cusum_threshold", self.cusum_threshold),
            ("bocpd_hazard", self.bocpd_hazard),
            ("bocpd_probability_threshold", self.bocpd_probability_threshold),
            ("activity_weight", self.activity_weight),
            ("return_weight", self.return_weight),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a real number")
            if not math.isfinite(float(value)):
                raise ValueError(f"{name} must be finite")

        if isinstance(self.baseline_period, bool) or not isinstance(self.baseline_period, int):
            raise TypeError("baseline_period must be an integer")
        if self.baseline_period < 2:
            raise ValueError("baseline_period must be >= 2")
        if self.baseline_threshold <= 0:
            raise ValueError("baseline_threshold must be > 0")
        if self.cusum_allowance < 0:
            raise ValueError("cusum_allowance must be >= 0")
        if self.cusum_threshold <= 0:
            raise ValueError("cusum_threshold must be > 0")
        if not 0 < self.bocpd_hazard < 1:
            raise ValueError("bocpd_hazard must be in (0, 1)")
        if not 0 < self.bocpd_probability_threshold <= 1:
            raise ValueError("bocpd_probability_threshold must be in (0, 1]")
        if isinstance(self.bocpd_max_run_length, bool) or not isinstance(
            self.bocpd_max_run_length, int
        ):
            raise TypeError("bocpd_max_run_length must be an integer")
        if not 1 <= self.bocpd_max_run_length <= 10_000:
            raise ValueError("bocpd_max_run_length must be in [1, 10000]")
        for name, value, minimum in (
            ("top_n", self.top_n, 1),
            ("candidate_cap", self.candidate_cap, 0),
            ("verification_window_days", self.verification_window_days, 0),
            ("confirmation_window_days", self.confirmation_window_days, 1),
            ("cooldown_days", self.cooldown_days, 0),
            ("max_consecutive_limit_up_days", self.max_consecutive_limit_up_days, 0),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
        if self.candidate_order == "rank_then_detect" and not self.needs_topn:
            raise ValueError("rank_then_detect requires an ablation with Top-N")
        if self.candidate_cap > 0 and self.needs_topn:
            raise ValueError("candidate_cap applies only to ablations without Top-N (B, C)")
        if self.verification_window_days > 0 and not self.needs_zscore:
            raise ValueError("verification_window_days applies only to ablation A")
        if self.activity_weight < 0 or self.return_weight < 0:
            raise ValueError("composite weights must be >= 0")
        if not math.isclose(
            self.activity_weight + self.return_weight, 1.0, rel_tol=0, abs_tol=1e-12
        ):
            raise ValueError("activity_weight + return_weight must equal 1")

    @property
    def needs_activity(self) -> bool:
        return self.ablation in ("C", "E", "G", "H")

    @property
    def needs_return(self) -> bool:
        return self.ablation in ("B", "D", "E", "F", "G", "H")

    @property
    def needs_topn(self) -> bool:
        return self.ablation in ("A", "D", "E", "F", "G", "H")

    @property
    def needs_zscore(self) -> bool:
        return self.ablation == "A"

    @property
    def columns(self) -> tuple[str, ...]:
        if self.needs_zscore:
            return ("close_zscore",)
        required: list[str] = []
        if self.needs_activity:
            required.append("turnover_log_robust_z")
        if self.needs_return:
            required.append("residual_return_robust_z")
        return tuple(required)

    def canonical(self) -> dict[str, Any]:
        return {
            "ablation": self.ablation,
            "candidate_order": self.candidate_order,
            "baseline_period": self.baseline_period,
            "baseline_threshold": self.baseline_threshold,
            "baseline_feature": "close_zscore" if self.needs_zscore else None,
            "cusum_allowance": self.cusum_allowance,
            "cusum_threshold": self.cusum_threshold,
            "bocpd_hazard": self.bocpd_hazard,
            "bocpd_max_run_length": self.bocpd_max_run_length,
            "bocpd_probability_threshold": self.bocpd_probability_threshold,
            "top_n": self.top_n,
            "candidate_cap": self.candidate_cap,
            "verification_window_days": self.verification_window_days,
            "confirmation_window_days": self.confirmation_window_days,
            "cooldown_days": self.cooldown_days,
            "activity_weight": self.activity_weight,
            "return_weight": self.return_weight,
            "max_consecutive_limit_up_days": self.max_consecutive_limit_up_days,
        }

    def feature_request_set(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequestSet | None:
        if not self.columns:
            return None
        if self.needs_zscore:
            requests = (
                FeatureRequest(
                    product=ZSCORE_PRODUCT,
                    column="close_zscore",
                    listing_ids=universe.listing_ids,
                    start_date=start_date,
                    end_date=end_date,
                    period=self.baseline_period,
                ),
            )
        else:
            requests = tuple(
                FeatureRequest(
                    product=CHANGE_POINT_PRODUCT,
                    column=column,
                    listing_ids=universe.listing_ids,
                    start_date=start_date,
                    end_date=end_date,
                )
                for column in self.columns
            )
        return FeatureRequestSet(requests)

    def feature_request(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequest | None:
        """Legacy Protocol adapter; multi-feature callers use feature_request_set."""
        requests = self.feature_request_set(universe, start_date, end_date)
        if requests is None:
            return None
        if len(requests.requests) == 1:
            return requests.requests[0]
        return None


__all__ = ["Ablation", "CandidateOrder", "ChangePointOnsetParams"]
