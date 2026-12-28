"""SMA Cross parameters — validated at construction, snapshotted on the run."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from datetime import date

    from nooshare_core.backtest.historical_runtime.universe import Universe

    from nooshare_core.strategy.infrastructure.feature_reader import FeatureRequest


@dataclass(frozen=True)
class SmaCrossParams:
    """Dual moving-average windows.

    ``short_window < long_window`` is required at construction: a pair that can
    never cross is a caller error, not a run that quietly emits nothing.
    """

    schema_version: ClassVar[str] = "1"

    short_window: int = 5
    long_window: int = 20

    def __post_init__(self) -> None:
        if not isinstance(self.short_window, int) or not isinstance(self.long_window, int):
            raise ValueError("short_window and long_window must be integers")
        if self.short_window < 1 or self.long_window < 2:
            raise ValueError("windows must be >= 1 (short) and >= 2 (long)")
        if self.short_window >= self.long_window:
            raise ValueError("short_window must be < long_window")

    @property
    def warmup_bars(self) -> int:
        """Closes a cross decision needs: the long window plus the previous day."""
        return self.long_window + 1

    def canonical(self) -> dict[str, Any]:
        return {"short_window": self.short_window, "long_window": self.long_window}

    def feature_request(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequest | None:
        """SMA Cross reads market bars only — it declares no feature input."""
        return None
