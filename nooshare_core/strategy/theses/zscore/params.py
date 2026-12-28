"""ZScore threshold parameters — validated at construction, snapshotted on the run."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from nooshare_core.strategy.infrastructure.feature_reader import (
    ZSCORE_PRODUCT,
    FeatureRequest,
)

if TYPE_CHECKING:
    from nooshare_core.backtest.historical_runtime.universe import Universe

ZScoreType = Literal["close", "volume"]


@dataclass(frozen=True)
class ZScoreParams:
    """Time-series z-score entry threshold.

    ``period`` is only checked for sanity here (a z-score needs at least two
    observations). Which periods the feature product actually publishes is
    Indicators' business, not a list Strategy should copy: an unsupported period
    fails the run at Preflight because the feature read comes back empty, which
    is a true statement about the data rather than a stale hard-coded allowlist.
    """

    schema_version: ClassVar[str] = "1"

    zscore_type: ZScoreType = "close"
    period: int = 20
    entry_threshold: float = 2.0

    def __post_init__(self) -> None:
        if self.zscore_type not in ("close", "volume"):
            raise ValueError(
                f"zscore_type must be 'close' or 'volume', got {self.zscore_type!r}"
            )
        if not isinstance(self.period, int) or isinstance(self.period, bool):
            raise ValueError("period must be an integer")
        if self.period < 2:
            raise ValueError("period must be >= 2 (a z-score needs two observations)")
        if self.entry_threshold <= 0:
            raise ValueError("entry_threshold must be > 0")

    @property
    def column(self) -> str:
        """Published feature column this thesis reads."""
        return f"{self.zscore_type}_zscore"

    def canonical(self) -> dict[str, Any]:
        return {
            "zscore_type": self.zscore_type,
            "period": self.period,
            "entry_threshold": self.entry_threshold,
        }

    def feature_request(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequest:
        return FeatureRequest(
            product=ZSCORE_PRODUCT,
            column=self.column,
            listing_ids=universe.listing_ids,
            start_date=start_date,
            end_date=end_date,
            period=self.period,
        )
