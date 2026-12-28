"""ZScore Top-N Cooldown parameters — validated at construction, snapshotted on the run."""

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

DEFAULT_COOLDOWN_DAYS = 21


@dataclass(frozen=True)
class ZScoreTopNParams:
    """Cross-sectional top-N selection with a trading-day cooldown.

    ``cooldown_days`` is counted in TRADING days on the Backtest calendar, not in
    calendar days and not in bars: with the default 21, a listing selected on day
    D is still cooling on D+21 and may be selected again on D+22.
    """

    schema_version: ClassVar[str] = "3"  # Phase 11 portfolio params

    zscore_type: ZScoreType = "close"
    period: int = 20
    entry_threshold: float = 2.0
    top_n: int = 10
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS
    stop_loss_pct: float | None = None
    # Phase 11 portfolio-level parameters
    max_positions: int = 3
    hold_days: int = 5
    verification_window_days: int = 7

    def __post_init__(self) -> None:
        if self.zscore_type not in ("close", "volume"):
            raise ValueError(
                f"zscore_type must be 'close' or 'volume', got {self.zscore_type!r}"
            )
        if not isinstance(self.period, int) or isinstance(self.period, bool):
            raise ValueError("period must be an integer")
        if self.period < 2:
            raise ValueError("period must be >= 2 (a z-score needs two observations)")
        if not isinstance(self.entry_threshold, (int, float)):
            raise ValueError("entry_threshold must be a number")
        if self.entry_threshold <= 0:
            raise ValueError("entry_threshold must be > 0")
        if not isinstance(self.top_n, int) or isinstance(self.top_n, bool):
            raise ValueError("top_n must be an integer")
        if self.top_n < 1:
            raise ValueError("top_n must be >= 1")
        if not isinstance(self.cooldown_days, int) or isinstance(self.cooldown_days, bool):
            raise ValueError("cooldown_days must be an integer")
        if self.cooldown_days < 0:
            raise ValueError("cooldown_days must be >= 0")
        if self.stop_loss_pct is not None:
            if not isinstance(self.stop_loss_pct, (int, float)):
                raise ValueError("stop_loss_pct must be a number or None")
            if self.stop_loss_pct >= 0:
                raise ValueError("stop_loss_pct must be negative (e.g., -0.10 for -10%)")
        if not isinstance(self.max_positions, int) or isinstance(self.max_positions, bool):
            raise ValueError("max_positions must be an integer")
        if self.max_positions < 1:
            raise ValueError("max_positions must be >= 1")
        if not isinstance(self.hold_days, int) or isinstance(self.hold_days, bool):
            raise ValueError("hold_days must be an integer")
        if self.hold_days < 1:
            raise ValueError("hold_days must be >= 1")
        if not isinstance(self.verification_window_days, int) or isinstance(self.verification_window_days, bool):
            raise ValueError("verification_window_days must be an integer")
        if self.verification_window_days < 1:
            raise ValueError("verification_window_days must be >= 1")

    @property
    def column(self) -> str:
        """Published feature column this thesis reads."""
        return f"{self.zscore_type}_zscore"

    def canonical(self) -> dict[str, Any]:
        return {
            "zscore_type": self.zscore_type,
            "period": self.period,
            "entry_threshold": self.entry_threshold,
            "top_n": self.top_n,
            "cooldown_days": self.cooldown_days,
            "stop_loss_pct": self.stop_loss_pct,
            "max_positions": self.max_positions,
            "hold_days": self.hold_days,
            "verification_window_days": self.verification_window_days,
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
