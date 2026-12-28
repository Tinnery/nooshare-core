"""RunUniverse — Strategy's run-time view of the research sample.

Backtest's ``Universe`` is a *load set*: every listing whose history the runtime
must have in memory. It is deliberately static for one run, because the data
loader and the runtime context are built once. A ``UniverseDataset`` is a
*per-day membership rule*: the same listing may be in scope on one day and out of
scope on the next. The two must never be confused — using the union as every
day's candidate list is exactly the bug this view prevents.

This module is the boundary between them:

  * ``DatasetRunUniverse`` wraps a published ``UniverseDataset`` and answers
    ``members_on`` / ``contains`` from stored membership intervals;
  * ``StaticRunUniverse`` wraps the legacy ``--universe-file`` list, where every
    listing is a member of every driven day (the historical meaning of a static
    universe is preserved, only its label changes);
  * both expose ``content_hash()`` and ``manifest()`` so a StrategyRun can freeze
    the research-sample identity it actually used.

``all_listing_ids`` is the union over the whole coverage. It exists so the Task
can build Backtest's runtime ``Universe`` for history loading — never to define a
day's candidates.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any, Protocol

from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.universes.dataset import UniverseDataset


class RunUniverse(Protocol):
    """The membership view a GenerateSignalRun consumes."""

    @property
    def all_listing_ids(self) -> tuple[str, ...]:
        """Union of listings that appear anywhere in the coverage, sorted."""
        ...

    @property
    def coverage(self) -> tuple[date, date] | None:
        """Inclusive ``(start, end)`` of the artifact, or None when unbounded."""
        ...

    def coverage_contains(self, start: date, end: date) -> bool:
        """Whether the inclusive ``[start, end]`` lies inside the coverage."""
        ...

    def members_on(self, trade_date: date) -> tuple[str, ...]:
        """Members on one day, de-duplicated and listing-id sorted."""
        ...

    def contains(self, listing_id: str, trade_date: date) -> bool:
        """Whether one listing is a member on one day."""
        ...

    def content_hash(self) -> str:
        """The research sample's content identity for the run manifest."""
        ...

    def manifest(self) -> dict[str, Any]:
        """JSON-serialisable identity frozen on the StrategyRun."""
        ...


class StaticRunUniverse:
    """Legacy Static Universe adapter.

    A static file means "these listings, for the whole run". It has no artifact
    coverage of its own, so ``coverage`` is None and every driven day gets the
    full set. It must never be persisted as a UniverseDataset: ``manifest()``
    labels it ``legacy_static`` so a reader cannot mistake it for one.
    """

    def __init__(self, universe: Universe) -> None:
        if not isinstance(universe, Universe):
            raise TypeError(
                f"StaticRunUniverse needs Backtest's Universe, got {type(universe).__name__}"
            )
        self._universe = universe

    @property
    def all_listing_ids(self) -> tuple[str, ...]:
        return self._universe.listing_ids

    @property
    def coverage(self) -> tuple[date, date] | None:
        return None

    def coverage_contains(self, start: date, end: date) -> bool:
        # A static universe is defined for the run it is handed to; the run's
        # own output window is validated separately.
        return True

    def members_on(self, trade_date: date) -> tuple[str, ...]:
        return self._universe.listing_ids

    def contains(self, listing_id: str, trade_date: date) -> bool:
        return listing_id in self._universe

    def content_hash(self) -> str:
        return self._universe.content_hash()

    def manifest(self) -> dict[str, Any]:
        return {
            "source": "legacy_static",
            "listing_ids": list(self._universe.listing_ids),
            "content_hash": self._universe.content_hash(),
            "tag": self._universe.tag(),
        }


class DatasetRunUniverse:
    """Adapter over one published UniverseDataset.

    Membership queries delegate to the domain object, so a day outside the
    dataset range raises instead of returning an empty set. The run has already
    checked that the dataset covers the whole driven window, so this is a
    defence against a caller skipping the check, not an expected path.
    """

    def __init__(self, dataset: UniverseDataset) -> None:
        if not isinstance(dataset, UniverseDataset):
            raise TypeError(
                f"DatasetRunUniverse needs a UniverseDataset, got {type(dataset).__name__}"
            )
        self._dataset = dataset

    @property
    def dataset(self) -> UniverseDataset:
        return self._dataset

    @property
    def all_listing_ids(self) -> tuple[str, ...]:
        return self._dataset.all_listing_ids

    @property
    def coverage(self) -> tuple[date, date]:
        return (self._dataset.start_date, self._dataset.end_date)

    def coverage_contains(self, start: date, end: date) -> bool:
        return self._dataset.coverage_contains(start, end)

    def members_on(self, trade_date: date) -> tuple[str, ...]:
        return self._dataset.members_on(trade_date)

    def contains(self, listing_id: str, trade_date: date) -> bool:
        return self._dataset.contains(listing_id, trade_date)

    def content_hash(self) -> str:
        return self._dataset.membership_content_hash()

    def manifest(self) -> dict[str, Any]:
        dataset = self._dataset
        content_hash = dataset.membership_content_hash()
        return {
            "source": "universe_dataset",
            "universe_dataset_id": dataset.dataset_id,
            "definition_id": dataset.definition.definition_id,
            "definition_version": dataset.definition.version,
            "definition_sha256": dataset.definition.definition_sha256(),
            "temporal_semantics": dataset.temporal_semantics,
            "membership_content_hash": content_hash,
            "date_range": [dataset.start_date.isoformat(), dataset.end_date.isoformat()],
            "listing_ids": list(dataset.all_listing_ids),
            "tag": f"universe_dataset[{dataset.distinct_listing_count}]:{content_hash[:16]}",
            "source_fingerprints": [dict(item) for item in dataset.source_fingerprints],
            "strategy_repo_commit_hash": dataset.strategy_repo_commit_hash,
        }


def static_run_universe(listing_ids: Iterable[str]) -> StaticRunUniverse:
    """Convenience for callers that hold IDs rather than a ``Universe``."""
    return StaticRunUniverse(Universe.of(listing_ids))


__all__ = [
    "DatasetRunUniverse",
    "RunUniverse",
    "StaticRunUniverse",
    "static_run_universe",
]
