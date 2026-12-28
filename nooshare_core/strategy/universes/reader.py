"""UniverseDataset Reader — load a published dataset once and verify it.

A reader has one job: do not hand back a dataset that the database cannot
justify. It loads the header and every membership row in two queries, rebuilds
the domain object, and recomputes the membership content hash before returning
anything. Hash, interval count and distinct-listing count must all agree with the
header; a mismatch is an integrity failure, not a warning.

Two consequences of the G2 header schema are made explicit here:

  * the header stores ``definition_id`` / ``definition_version`` /
    ``definition_sha256``, not the full Definition. The Reader resolves the
    definition from the code catalog and refuses the dataset if this checkout
    cannot reproduce that identity. A dataset is readable where its Definition
    is still present with the same content — that is what makes the hash an
    identity rather than a label;
  * ``UniverseDataset`` has no place for builder semantics or the exclusion
    summary, so ``header()`` exposes the stored header for audit/lineage. The
    four required read methods all go through ``get()`` and therefore through
    the same integrity checks.

Intervals are cached per reader instance after the first load. The production
pattern is "load one dataset, ask for many days": a per-day SQL query would turn
one immutable artifact into thousands of round trips.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from nooshare_core.strategy.universes import catalog
from nooshare_core.strategy.universes.dataset import (
    TEMPORAL_SEMANTICS_VALID_TIME,
    UniverseDataset,
)
from nooshare_core.strategy.universes.membership import (
    MembershipError,
    MembershipInterval,
    normalize_intervals,
)
from nooshare_core.warehouse.repositories.strategy.universe_datasets import (
    read_header_row,
    read_membership_rows,
)


class UniverseDatasetNotFoundError(LookupError):
    """No dataset exists for the requested id."""


class UniverseDatasetIntegrityError(RuntimeError):
    """The stored dataset is incomplete or no longer matches its identity."""


@dataclass(frozen=True)
class StoredUniverseDatasetHeader:
    """The stored header, as published. Membership rows live separately."""

    universe_dataset_id: str
    definition_id: str
    definition_version: str
    definition_sha256: str
    start_date: date
    end_date: date
    temporal_semantics: str
    membership_content_hash: str
    member_interval_count: int
    distinct_listing_count: int
    builder_semantics_version: str
    exclusion_summary: dict[str, int]
    source_fingerprints: tuple[dict[str, Any], ...]
    strategy_repo_commit_hash: str
    created_at: datetime


def _canonical_dataset_id(dataset_id: str | uuid.UUID) -> str:
    try:
        return str(uuid.UUID(str(dataset_id)))
    except (TypeError, ValueError):
        raise UniverseDatasetNotFoundError(
            f"universe_dataset_id {dataset_id!r} is not a UUID, so no dataset can exist"
        ) from None


class UniverseDatasetReader:
    """Read-only access to published UniverseDatasets, with per-instance caching."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url
        self._headers: dict[str, StoredUniverseDatasetHeader] = {}
        self._datasets: dict[str, UniverseDataset] = {}

    # --- header ------------------------------------------------------------

    def header(self, dataset_id: str | uuid.UUID) -> StoredUniverseDatasetHeader:
        """Return the stored header without rebuilding the membership."""
        canonical = _canonical_dataset_id(dataset_id)
        cached = self._headers.get(canonical)
        if cached is not None:
            return cached

        row = read_header_row(self._db_url, uuid.UUID(canonical))
        if row is None:
            raise UniverseDatasetNotFoundError(
                f"universe_dataset_id {canonical} does not exist"
            )

        header = StoredUniverseDatasetHeader(
            universe_dataset_id=str(row[0]),
            definition_id=row[1],
            definition_version=row[2],
            definition_sha256=row[3],
            start_date=row[4],
            end_date=row[5],
            temporal_semantics=row[6],
            membership_content_hash=row[7],
            member_interval_count=row[8],
            distinct_listing_count=row[9],
            builder_semantics_version=row[10],
            exclusion_summary=dict(row[11] or {}),
            source_fingerprints=tuple(row[12] or ()),
            strategy_repo_commit_hash=row[13],
            created_at=row[14],
        )
        self._headers[canonical] = header
        return header

    # --- dataset -----------------------------------------------------------

    def read_intervals(self, dataset_id: str | uuid.UUID) -> tuple[MembershipInterval, ...]:
        """Return the canonical intervals, after the full integrity check."""
        return self.get(dataset_id).intervals

    def all_listing_ids(self, dataset_id: str | uuid.UUID) -> tuple[str, ...]:
        """The union of listings that appear anywhere in the dataset, sorted."""
        return self.get(dataset_id).all_listing_ids

    def members_on(self, dataset_id: str | uuid.UUID, trade_date: date) -> tuple[str, ...]:
        """The members on one day, de-duplicated and listing-id sorted.

        A day outside the dataset's inclusive range raises
        ``UniverseCoverageError`` rather than returning an empty tuple: "not
        covered" and "no members" are different answers and must not collapse
        into one.
        """
        return self.get(dataset_id).members_on(trade_date)

    def contains(self, dataset_id: str | uuid.UUID, listing_id: str, trade_date: date) -> bool:
        """Whether one listing is a member on one day."""
        return self.get(dataset_id).contains(listing_id, trade_date)

    def get(self, dataset_id: str | uuid.UUID) -> UniverseDataset:
        """Load, verify and cache one published dataset."""
        canonical = _canonical_dataset_id(dataset_id)
        cached = self._datasets.get(canonical)
        if cached is not None:
            return cached

        header = self.header(canonical)
        if header.temporal_semantics != TEMPORAL_SEMANTICS_VALID_TIME:
            raise UniverseDatasetIntegrityError(
                f"{canonical} claims temporal_semantics "
                f"{header.temporal_semantics!r}; this reader only implements "
                f"{TEMPORAL_SEMANTICS_VALID_TIME!r}"
            )

        rows = read_membership_rows(self._db_url, uuid.UUID(canonical))
        if not rows:
            raise UniverseDatasetIntegrityError(
                f"{canonical} has no membership rows; a published dataset is never empty"
            )

        intervals = tuple(
            MembershipInterval(
                listing_id=str(row[0]),
                valid_from=row[1],
                valid_to_exclusive=row[2],
            )
            for row in rows
        )
        try:
            intervals = normalize_intervals(intervals)
        except MembershipError as exc:
            raise UniverseDatasetIntegrityError(
                f"{canonical} contains invalid membership intervals: {exc}"
            ) from None

        try:
            definition = catalog.resolve(header.definition_id)
        except ValueError:
            raise UniverseDatasetIntegrityError(
                f"{canonical} was published with definition "
                f"{header.definition_id!r}, which this checkout does not provide; "
                "the definition identity cannot be reproduced"
            ) from None
        if definition.version != header.definition_version:
            raise UniverseDatasetIntegrityError(
                f"{canonical} was published with definition "
                f"{header.definition_id}@{header.definition_version}, but this "
                f"checkout has @{definition.version}"
            )
        if definition.definition_sha256() != header.definition_sha256:
            raise UniverseDatasetIntegrityError(
                f"{canonical} definition_sha256 does not match the catalog "
                "definition; the definition was changed without a new identity"
            )

        dataset = UniverseDataset(
            dataset_id=header.universe_dataset_id,
            definition=definition,
            start_date=header.start_date,
            end_date=header.end_date,
            intervals=intervals,
            source_fingerprints=header.source_fingerprints,
            strategy_repo_commit_hash=header.strategy_repo_commit_hash,
            temporal_semantics=header.temporal_semantics,
            created_at=header.created_at,
        )

        recomputed = dataset.membership_content_hash()
        if recomputed != header.membership_content_hash:
            raise UniverseDatasetIntegrityError(
                f"{canonical} membership content hash mismatch: stored "
                f"{header.membership_content_hash[:12]}, recomputed "
                f"{recomputed[:12]}"
            )
        if dataset.member_interval_count != header.member_interval_count:
            raise UniverseDatasetIntegrityError(
                f"{canonical} stores {dataset.member_interval_count} intervals, "
                f"header claims {header.member_interval_count}"
            )
        if dataset.distinct_listing_count != header.distinct_listing_count:
            raise UniverseDatasetIntegrityError(
                f"{canonical} contains {dataset.distinct_listing_count} listings, "
                f"header claims {header.distinct_listing_count}"
            )

        self._datasets[canonical] = dataset
        return dataset


__all__ = [
    "StoredUniverseDatasetHeader",
    "UniverseDatasetIntegrityError",
    "UniverseDatasetNotFoundError",
    "UniverseDatasetReader",
]
