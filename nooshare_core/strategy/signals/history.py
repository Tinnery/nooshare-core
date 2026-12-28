"""Load an explicit historical Signal Dataset for Strategy cooldown continuation.

The history is a *named input*, never "the latest run". The caller passes a
strategy_run_id; this module verifies that the dataset exists, is a v2 dataset
with explicit decision days, and reads the owning StrategyRun's plugin/params so
the Task can refuse mixing different strategy instances.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION_V2,
    SignalDataset,
)
from nooshare_core.warehouse.repositories.strategy.signal_runs import read_strategy_run_meta


class HistorySignalError(ValueError):
    """The requested history cannot be used for cooldown continuation."""


@dataclass(frozen=True)
class HistorySignalDataset:
    strategy_run_id: str
    plugin_id: str
    params: dict
    content_hash: str
    dataset: SignalDataset

    @property
    def last_decision_day(self) -> date:
        return max(self.dataset.decision_days)

    def cooldown_state(self) -> dict[str, object]:
        """State consumed by a Thesis's ``restore_state`` method."""
        last_entry: dict[str, date] = {}
        for signal in self.dataset.signals:
            if signal.action.value != "ENTRY":
                continue
            previous = last_entry.get(signal.listing_id)
            if previous is None or signal.signal_date > previous:
                last_entry[signal.listing_id] = signal.signal_date
        previous_selection = {
            row.listing_id for row in self.dataset.selection_on(self.last_decision_day)
        }
        return {
            "last_entry": {
                listing_id: day.isoformat() for listing_id, day in last_entry.items()
            },
            "previous_selection": sorted(previous_selection),
            "last_decision_day": self.last_decision_day.isoformat(),
        }


def load_history_signal_dataset(
    db_url: str, strategy_run_id: str
) -> HistorySignalDataset:
    reader = PgSignalDatasetReader(db_url)
    dataset = reader.read(strategy_run_id)
    if dataset.schema_version != SIGNAL_DATASET_SCHEMA_VERSION_V2:
        raise HistorySignalError(
            f"history {strategy_run_id!r} uses {dataset.schema_version!r}; "
            "cooldown continuation requires an explicit selection snapshot (p0.v2)"
        )
    if not dataset.decision_days:
        raise HistorySignalError(
            f"history {strategy_run_id!r} has no decision days; refusing to infer "
            "cooldown state from an event list"
        )
    row = read_strategy_run_meta(db_url, strategy_run_id)
    if row is None:
        raise HistorySignalError(f"history strategy_run {strategy_run_id!r} not found")
    return HistorySignalDataset(
        strategy_run_id=strategy_run_id,
        plugin_id=row[0],
        params=dict(row[1] or {}),
        content_hash=row[2],
        dataset=dataset,
    )


__all__ = [
    "HistorySignalDataset",
    "HistorySignalError",
    "load_history_signal_dataset",
]
