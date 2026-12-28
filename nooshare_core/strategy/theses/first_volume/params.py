"""First Volume parameters — validated at construction, snapshotted on the run."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from datetime import date

    from nooshare_core.backtest.historical_runtime.universe import Universe

    from nooshare_core.strategy.infrastructure.feature_reader import FeatureRequest


@dataclass(frozen=True)
class FirstVolumeParams:
    """Trailing-volume baseline and the ratio that counts as a first spurt.

    ``volume_ratio_threshold > 1`` is required: a ratio at or below 1 is not a
    spurt, and accepting it would turn the thesis into "signal every day".
    """

    schema_version: ClassVar[str] = "1"

    baseline_days: int = 10
    volume_ratio_threshold: float = 2.0

    def __post_init__(self) -> None:
        if not isinstance(self.baseline_days, int) or isinstance(self.baseline_days, bool):
            raise ValueError("baseline_days must be an integer")
        if self.baseline_days < 1:
            raise ValueError("baseline_days must be >= 1")
        if self.volume_ratio_threshold <= 1:
            raise ValueError("volume_ratio_threshold must be > 1")

    @property
    def warmup_bars(self) -> int:
        """Bars needed to compare today's ratio with yesterday's."""
        return self.baseline_days + 2

    def canonical(self) -> dict[str, Any]:
        return {
            "baseline_days": self.baseline_days,
            "volume_ratio_threshold": self.volume_ratio_threshold,
        }

    def feature_request(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequest | None:
        """First Volume reads market volumes only — no feature input."""
        return None
