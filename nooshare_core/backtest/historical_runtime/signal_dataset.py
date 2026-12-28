"""Immutable Signal Dataset and its read-only consumer contract.

The Signal Dataset is the cross-repo handoff artifact: Strategy produces and
publishes it (writing ``strategy_lab.signal_dataset``); Backtest consumes it
read-only via a SignalDatasetReader. Per matrix.md §4 and p0-scratch-design
§3.5/§5.3, the dataset is immutable once published, carries a Schema Version,
a content hash, a row count, and a deterministic ordering, and is keyed by the
StrategyRun identity.

The content-hash canonicalization below is the SINGLE shared definition. The
Strategy writer imports ``canonical_signal`` / ``dataset_content_hash`` from
this module so that a hash computed at write time in nooshare-strategy is
byte-identical to the one recomputed at read time in nooshare-backtest. This is
what makes the "BacktestRun records StrategyRun ID + Schema Version + Content
Hash" replay guarantee verifiable across two independent repos.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from nooshare_core.backtest.historical_runtime.models import Signal

# Schema version of the P0 Signal Dataset contract. Bump only on a
# contract-breaking change; BacktestRun records this alongside the content hash.
SIGNAL_DATASET_SCHEMA_VERSION = "p0.v1"
SIGNAL_DATASET_SCHEMA_VERSION_V2 = "p0.v2"
"""v2 adds an explicit daily selection snapshot; v1 remains event-only."""


def canonical_signal(signal: Signal) -> dict[str, object]:
    """Stable, JSON-serializable projection of a Signal for hashing.

    Only research-content fields participate in the identity hash. Volatile or
    transport-level fields are excluded so the hash is reproducible across the
    writing repo (Strategy) and the reading repo (Backtest).
    """
    return {
        "strategy_run_id": signal.strategy_run_id,
        "listing_id": signal.listing_id,
        "signal_date": signal.signal_date.isoformat(),
        "action": signal.action.value,
        "score": None if signal.score is None else float(signal.score),
        "reason": signal.reason,
    }


@dataclass(frozen=True)
class Selection:
    """One listing's rank in a decision day's Top-N target set."""

    signal_date: date
    listing_id: str
    rank: int
    score: float | None = None

    def canonical(self) -> dict[str, object]:
        return {
            "signal_date": self.signal_date.isoformat(),
            "listing_id": self.listing_id,
            "rank": self.rank,
            "score": None if self.score is None else float(self.score),
        }


def canonical_selection(selection: Selection) -> dict[str, object]:
    """Stable projection of a selection row for hashing."""
    return selection.canonical()


def sort_selections(selections: Iterable[Selection]) -> tuple[Selection, ...]:
    return tuple(
        sorted(selections, key=lambda s: (s.signal_date, s.rank, s.listing_id))
    )


def dataset_content_hash(
    signals: Sequence[Signal],
    selections: Sequence[Selection] = (),
    decision_days: Sequence[date] = (),
) -> str:
    """SHA-256 over the deterministic dataset content.

    For a v1 dataset (no selection rows and no decision days) the payload is
    exactly the legacy signal list, so historical hashes stay stable. A v2
    dataset additionally commits the explicit decision days and ranked selection
    rows; an empty decision day is represented by ``decision_days`` and therefore
    cannot be confused with "no row was written".
    """
    ordered = sorted(
        signals,
        key=lambda s: (s.signal_date, s.listing_id, s.action.value),
    )
    signal_payload = [canonical_signal(s) for s in ordered]
    if not selections and not decision_days:
        canonical = json.dumps(
            signal_payload,
            sort_keys=True,
            separators=(",", ":"),
        )
    else:
        ordered_selections = sort_selections(selections)
        canonical = json.dumps(
            {
                "decision_days": [d.isoformat() for d in sorted(decision_days)],
                "selections": [canonical_selection(s) for s in ordered_selections],
                "signals": signal_payload,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sort_signals(signals: Iterable[Signal]) -> tuple[Signal, ...]:
    """Return signals in the canonical deterministic order."""
    return tuple(
        sorted(signals, key=lambda s: (s.signal_date, s.listing_id, s.action.value))
    )


@dataclass(frozen=True)
class SignalDataset:
    """An immutable Signal Dataset belonging to one StrategyRun.

    ``signals`` are executable ENTRY/EXIT events. ``selections`` plus
    ``decision_days`` are the explicit daily target set: a day with no selected
    listing still appears in ``decision_days`` so a consumer cannot interpret a
    missing row as hold or exit.
    """

    strategy_run_id: str
    schema_version: str
    signals: tuple[Signal, ...]
    selections: tuple[Selection, ...] = ()
    decision_days: tuple[date, ...] = ()

    @classmethod
    def of(
        cls,
        signals: Iterable[Signal],
        strategy_run_id: str,
        schema_version: str = SIGNAL_DATASET_SCHEMA_VERSION,
        selections: Iterable[Selection] = (),
        decision_days: Iterable[date] = (),
    ) -> SignalDataset:
        ordered = sort_signals(signals)
        for s in ordered:
            if s.strategy_run_id != strategy_run_id:
                raise ValueError(
                    "signal strategy_run_id "
                    f"{s.strategy_run_id!r} != dataset {strategy_run_id!r}"
                )
        ordered_selections = sort_selections(selections)
        days = tuple(sorted(set(decision_days)))
        if (ordered_selections or days) and schema_version == SIGNAL_DATASET_SCHEMA_VERSION:
            raise ValueError(
                "selection snapshots require schema version "
                f"{SIGNAL_DATASET_SCHEMA_VERSION_V2!r}, got {schema_version!r}"
            )
        if ordered_selections and not days:
            raise ValueError("selection rows require explicit decision_days")
        by_day: dict[date, list[Selection]] = {}
        for selection in ordered_selections:
            if selection.signal_date not in days:
                raise ValueError(
                    f"selection for {selection.signal_date} is not in decision_days"
                )
            by_day.setdefault(selection.signal_date, []).append(selection)
        for day in days:
            rows = by_day.get(day, [])
            if len({row.listing_id for row in rows}) != len(rows):
                raise ValueError(f"duplicate listing in selection for {day}")
            if len({row.rank for row in rows}) != len(rows):
                raise ValueError(f"duplicate rank in selection for {day}")
            if any(row.rank < 1 for row in rows):
                raise ValueError(f"selection rank must be positive for {day}")
        return cls(
            strategy_run_id=strategy_run_id,
            schema_version=schema_version,
            signals=ordered,
            selections=ordered_selections,
            decision_days=days,
        )

    @property
    def row_count(self) -> int:
        return len(self.signals)

    def content_hash(self) -> str:
        return dataset_content_hash(self.signals, self.selections, self.decision_days)

    @property
    def selection_row_count(self) -> int:
        return len(self.selections)

    def listing_ids(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for s in self.signals:
            seen.setdefault(s.listing_id, None)
        for selection in self.selections:
            seen.setdefault(selection.listing_id, None)
        return tuple(seen.keys())

    def selection_on(self, trade_date: date) -> tuple[Selection, ...]:
        """The ranked target set for one explicit decision day."""
        if trade_date not in self.decision_days:
            raise KeyError(f"{trade_date} is not a decision day of this dataset")
        return tuple(s for s in self.selections if s.signal_date == trade_date)

    def is_decision_day(self, trade_date: date) -> bool:
        return trade_date in self.decision_days

    def signals_on(self, trade_date: date) -> list[Signal]:
        """Signals decided exactly on ``trade_date`` (stable order)."""
        return [s for s in self.signals if s.signal_date == trade_date]

    def date_range(self) -> tuple[date, date] | None:
        dates = [s.signal_date for s in self.signals]
        dates.extend(self.decision_days)
        if not dates:
            return None
        return (min(dates), max(dates))


class SignalDatasetReader(Protocol):
    """Read-only consumer of a published Signal Dataset.

    Implementations MUST verify StrategyRun identity, schema version, row count
    and content hash before handing the dataset to the Host, and MUST refuse a
    dataset that is missing, incomplete, or hash-mismatched (Preflight reject —
    see historical-decision-runtime-construction.md §"数据与 Schema 所有权").
    """

    def read(self, strategy_run_id: str) -> SignalDataset:
        ...


@dataclass(frozen=True)
class InMemorySignalDatasetReader:
    """Single-repo reader backed by an already-built dataset.

    Used by Backtest Host/Contract tests (with the Stub Plugin) so the full
    consumption->execution->ledger loop is exercised without PostgreSQL. The
    real cross-repo path uses the Psycopg-backed reader against
    ``strategy_lab.signal_dataset``.
    """

    dataset: SignalDataset

    def read(self, strategy_run_id: str) -> SignalDataset:
        if strategy_run_id != self.dataset.strategy_run_id:
            raise KeyError(
                f"unknown strategy_run_id {strategy_run_id!r}; "
                f"reader holds {self.dataset.strategy_run_id!r}"
            )
        return self.dataset
