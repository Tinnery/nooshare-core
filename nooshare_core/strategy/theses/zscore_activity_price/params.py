"""Validated parameters for the ZScore -> Activity -> Price stage study."""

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

Arm = Literal["Z", "ZA", "ZP", "ZAP", "AP"]

ARM_NAMES: tuple[Arm, ...] = ("Z", "ZA", "ZP", "ZAP", "AP")


@dataclass(frozen=True)
class ZScoreActivityPriceParams:
    """One preregisterable arm of the stage study (Design §10.4 / §10.5).

    ``Z`` is the frozen Close ZScore Top-N entry baseline observed at the
    ZCandidate day; ``ZA`` adds an Activity onset; ``ZP`` adds a positive
    Price crossing without the Activity stage; ``ZAP`` is the three-stage
    main flow; ``AP`` drops the ZScore entry and starts at an Activity
    onset. Every arm shares the same detectors, windows and refractory
    rule; only the declared stage conditions differ. No composite
    cross-sectional ranking is applied in any arm.
    """

    schema_version: ClassVar[str] = "1"

    arm: Arm = "ZAP"
    baseline_period: int = 20
    baseline_threshold: float = 2.0
    top_n: int = 10
    z_to_activity_window_days: int = 20
    z_to_price_window_days: int = 20
    activity_to_price_window_days: int = 20
    cusum_allowance: float = 0.5
    cusum_threshold: float = 5.0
    refractory_days: int = 40

    def __post_init__(self) -> None:
        if self.arm not in ARM_NAMES:
            raise ValueError(f"arm must be one of {', '.join(ARM_NAMES)}")
        for name, value, minimum in (
            ("baseline_period", self.baseline_period, 2),
            ("top_n", self.top_n, 1),
            ("z_to_activity_window_days", self.z_to_activity_window_days, 1),
            ("z_to_price_window_days", self.z_to_price_window_days, 1),
            ("activity_to_price_window_days", self.activity_to_price_window_days, 1),
            ("refractory_days", self.refractory_days, 1),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
        for name, value in (
            ("baseline_threshold", self.baseline_threshold),
            ("cusum_allowance", self.cusum_allowance),
            ("cusum_threshold", self.cusum_threshold),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a real number")
            if not math.isfinite(float(value)):
                raise ValueError(f"{name} must be finite")
        if self.baseline_threshold <= 0:
            raise ValueError("baseline_threshold must be > 0")
        if self.cusum_allowance < 0 or self.cusum_threshold <= 0:
            raise ValueError("cusum_allowance must be >= 0 and cusum_threshold > 0")

    @property
    def needs_zscore(self) -> bool:
        return self.arm != "AP"

    @property
    def needs_activity(self) -> bool:
        return self.arm in ("ZA", "ZAP", "AP")

    @property
    def needs_return(self) -> bool:
        return self.arm in ("ZP", "ZAP", "AP")

    @property
    def columns(self) -> tuple[str, ...]:
        required: list[str] = []
        if self.needs_zscore:
            required.append("close_zscore")
        if self.needs_activity:
            required.append("turnover_log_robust_z")
        if self.needs_return:
            required.append("residual_return_robust_z")
        return tuple(required)

    def canonical(self) -> dict[str, Any]:
        """Every parameter field: runs that differ in any controlled variable
        must not share a ``params_sha256``."""
        return {
            "arm": self.arm,
            "baseline_period": self.baseline_period,
            "baseline_threshold": self.baseline_threshold,
            "top_n": self.top_n,
            "z_to_activity_window_days": self.z_to_activity_window_days,
            "z_to_price_window_days": self.z_to_price_window_days,
            "activity_to_price_window_days": self.activity_to_price_window_days,
            "cusum_allowance": self.cusum_allowance,
            "cusum_threshold": self.cusum_threshold,
            "refractory_days": self.refractory_days,
        }

    def feature_request_set(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequestSet | None:
        requests: list[FeatureRequest] = []
        for column in self.columns:
            requests.append(
                FeatureRequest(
                    product=ZSCORE_PRODUCT if column == "close_zscore" else CHANGE_POINT_PRODUCT,
                    column=column,
                    listing_ids=universe.listing_ids,
                    start_date=start_date,
                    end_date=end_date,
                    period=self.baseline_period if column == "close_zscore" else None,
                )
            )
        return FeatureRequestSet(tuple(requests))


__all__ = ["ARM_NAMES", "Arm", "ZScoreActivityPriceParams"]
