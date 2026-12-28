"""UniverseDataset Writer — validate, assemble, and publish immutably.

The Writer is the last gate before PostgreSQL. It does not decide scope: the
Definition says which listings are research scope, the Builder computes
membership, and this module only refuses to publish something that is not a
complete, self-consistent dataset.

Two independent layers enforce the same hard rules, on purpose:

  * ``universes.dataset.UniverseDataset`` normalises intervals and rejects
    overlap when the object is constructed (the Dataset Validator);
  * ``validate_intervals`` here re-checks UUIDs, coverage and overlap instead of
    trusting its caller (the Writer), and ``normalize_intervals`` is the shared
    implementation of ordering/merging/overlap detection.

Publishing is one transaction: header, every membership row, a row-count check,
then commit. There is no ``ON CONFLICT DO UPDATE`` and no "repair" path. An
existing ``universe_dataset_id`` is refused, because a published dataset is
immutable; corrections are a new dataset id. The same membership may be
republished under a new id — the content hash stays the same, which is exactly
how a consumer distinguishes "same content" from "same publication".

The membership content hash covers sorted ``(listing_id, valid_from,
valid_to_exclusive)`` and excludes ``created_at``, the dataset id, source
fingerprints and the generating commit. Those are identity/provenance facts, not
membership content.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from nooshare_core.strategy.universes.dataset import (
    TEMPORAL_SEMANTICS_VALID_TIME,
    UniverseDataset,
    membership_content_hash,
)
from nooshare_core.strategy.universes.membership import (
    MembershipError,
    MembershipInterval,
    normalize_intervals,
)
from nooshare_core.warehouse.repositories.strategy.universe_datasets import (
    UniverseDatasetConflictError as _WarehouseConflictError,
    insert_universe_dataset,
)

log = logging.getLogger(__name__)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")


class UniverseDatasetValidationError(ValueError):
    """The dataset is not complete or self-consistent enough to publish."""


class UniverseDatasetConflictError(RuntimeError):
    """An existing universe_dataset_id was re-published. Published datasets are immutable."""


@dataclass(frozen=True)
class UniverseDatasetRecord:
    """Everything one immutable UniverseDataset records, frozen before publication."""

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
    intervals: tuple[MembershipInterval, ...]


def validate_intervals(
    intervals: Iterable[MembershipInterval], start_date: date, end_date: date
) -> tuple[MembershipInterval, ...]:
    """Validate raw membership rows; return canonical ``(listing_id, valid_from)`` order.

    A caller can hand in any order. Overlapping rows for one listing are a data
    defect, not a precedence question: ``normalize_intervals`` raises instead of
    choosing a winner. Intervals must stay inside the dataset's inclusive range.
    """
    materialized = tuple(intervals)
    if not materialized:
        raise UniverseDatasetValidationError(
            "an empty UniverseDataset cannot be published"
        )

    end_exclusive = end_date + timedelta(days=1)
    for interval in materialized:
        try:
            uuid.UUID(interval.listing_id)
        except (AttributeError, TypeError, ValueError):
            raise UniverseDatasetValidationError(
                f"listing_id {interval.listing_id!r} is not a Marketdata Listing UUID"
            ) from None
        if interval.valid_from < start_date:
            raise UniverseDatasetValidationError(
                f"interval for {interval.listing_id} starts {interval.valid_from}, "
                f"before the dataset range start {start_date}"
            )
        upper = interval.valid_to_exclusive or end_exclusive
        if upper > end_exclusive:
            raise UniverseDatasetValidationError(
                f"interval for {interval.listing_id} ends "
                f"{interval.valid_to_exclusive}, after the dataset range end "
                f"{end_date} (exclusive {end_exclusive})"
            )

    try:
        return normalize_intervals(materialized)
    except MembershipError as exc:
        raise UniverseDatasetValidationError(str(exc)) from None


def _validate_fingerprint(fingerprint: Mapping[str, Any]) -> None:
    if not isinstance(fingerprint, Mapping) or not fingerprint:
        raise UniverseDatasetValidationError(
            "each source fingerprint must be a non-empty mapping"
        )
    for name in ("source_product", "predicate"):
        value = fingerprint.get(name)
        if not isinstance(value, str) or not value.strip():
            raise UniverseDatasetValidationError(
                f"source fingerprint {name} must be a non-empty string"
            )
    fields = fingerprint.get("fields")
    if (
        isinstance(fields, (str, bytes))
        or not isinstance(fields, Sequence)
        or not fields
        or any(not isinstance(field, str) or not field for field in fields)
    ):
        raise UniverseDatasetValidationError(
            "source fingerprint fields must be a non-empty sequence of column names"
        )
    for name in ("requested_start", "requested_end"):
        try:
            date.fromisoformat(fingerprint[name])
        except (KeyError, TypeError, ValueError):
            raise UniverseDatasetValidationError(
                f"source fingerprint {name} must be an ISO date"
            ) from None
    row_count = fingerprint.get("row_count")
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 0:
        raise UniverseDatasetValidationError(
            "source fingerprint row_count must be a non-negative integer"
        )
    if not isinstance(fingerprint.get("content_hash"), str) or not _SHA256_RE.fullmatch(
        fingerprint["content_hash"]
    ):
        raise UniverseDatasetValidationError(
            "source fingerprint content_hash must be a real 64-char lowercase hex digest"
        )
    try:
        json.dumps(fingerprint, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise UniverseDatasetValidationError(
            f"source fingerprint is not JSON-serialisable: {exc}"
        ) from None


def _validate_exclusion_summary(summary: Mapping[str, int]) -> dict[str, int]:
    if not isinstance(summary, Mapping):
        raise UniverseDatasetValidationError("exclusion_summary must be a mapping")
    cleaned: dict[str, int] = {}
    for reason, count in summary.items():
        if not isinstance(reason, str) or not reason:
            raise UniverseDatasetValidationError(
                "exclusion_summary keys must be non-empty reason strings"
            )
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise UniverseDatasetValidationError(
                f"exclusion_summary[{reason!r}] must be a non-negative integer"
            )
        if count:
            cleaned[reason] = count
    return dict(sorted(cleaned.items()))


def prepare_dataset(
    dataset: UniverseDataset,
    *,
    builder_semantics_version: str,
    exclusion_summary: Mapping[str, int],
) -> UniverseDatasetRecord:
    """Validate a domain dataset and assemble the immutable header + rows.

    Failures here happen before any connection is opened, so a bad dataset
    cannot leave a half-written publication behind.
    """
    if not isinstance(dataset, UniverseDataset):
        raise TypeError(f"dataset must be a UniverseDataset, got {type(dataset).__name__}")
    try:
        uuid.UUID(dataset.dataset_id)
    except (TypeError, ValueError):
        raise UniverseDatasetValidationError(
            f"universe_dataset_id {dataset.dataset_id!r} must be a UUID "
            "(the Warehouse primary key)"
        ) from None

    if not isinstance(builder_semantics_version, str) or not builder_semantics_version.strip():
        raise UniverseDatasetValidationError(
            "builder_semantics_version must be a non-empty string"
        )
    if dataset.temporal_semantics != TEMPORAL_SEMANTICS_VALID_TIME:
        raise UniverseDatasetValidationError(
            f"unsupported temporal_semantics {dataset.temporal_semantics!r}"
        )
    if not _COMMIT_RE.fullmatch(dataset.strategy_repo_commit_hash or ""):
        raise UniverseDatasetValidationError(
            "strategy_repo_commit_hash must be a real git commit hash, got "
            f"{dataset.strategy_repo_commit_hash!r}"
        )
    if not dataset.source_fingerprints:
        raise UniverseDatasetValidationError(
            "a published UniverseDataset needs at least one source fingerprint"
        )
    fingerprints = tuple(dict(item) for item in dataset.source_fingerprints)
    for fingerprint in fingerprints:
        _validate_fingerprint(fingerprint)

    intervals = validate_intervals(
        dataset.intervals, dataset.start_date, dataset.end_date
    )
    definition_sha256 = dataset.definition.definition_sha256()
    if not _SHA256_RE.fullmatch(definition_sha256):
        raise UniverseDatasetValidationError(
            "definition_sha256 is not a real 64-char lowercase hex digest"
        )

    return UniverseDatasetRecord(
        universe_dataset_id=dataset.dataset_id,
        definition_id=dataset.definition.definition_id,
        definition_version=dataset.definition.version,
        definition_sha256=definition_sha256,
        start_date=dataset.start_date,
        end_date=dataset.end_date,
        temporal_semantics=dataset.temporal_semantics,
        membership_content_hash=membership_content_hash(intervals),
        member_interval_count=len(intervals),
        distinct_listing_count=len({interval.listing_id for interval in intervals}),
        builder_semantics_version=builder_semantics_version,
        exclusion_summary=_validate_exclusion_summary(exclusion_summary),
        source_fingerprints=fingerprints,
        strategy_repo_commit_hash=dataset.strategy_repo_commit_hash,
        intervals=intervals,
    )


def persist_universe_dataset(db_url: str, record: UniverseDatasetRecord) -> None:
    """Publish header + membership in a single transaction.

    ``existing id`` is checked explicitly so the failure is a clear conflict
    rather than a primary-key traceback; the unique constraint still closes the
    concurrent race. Every insert is plain INSERT. The row count is verified
    inside the transaction, before commit, so a partial write cannot be
    committed as a complete dataset.
    """
    if record.member_interval_count != len(record.intervals):
        raise UniverseDatasetValidationError(
            f"record claims {record.member_interval_count} intervals but carries "
            f"{len(record.intervals)}"
        )
    if record.distinct_listing_count != len(
        {interval.listing_id for interval in record.intervals}
    ):
        raise UniverseDatasetValidationError(
            "record distinct_listing_count does not match its intervals"
        )

    header = {
        "universe_dataset_id": record.universe_dataset_id,
        "definition_id": record.definition_id,
        "definition_version": record.definition_version,
        "definition_sha256": record.definition_sha256,
        "start_date": record.start_date,
        "end_date": record.end_date,
        "temporal_semantics": record.temporal_semantics,
        "membership_content_hash": record.membership_content_hash,
        "member_interval_count": record.member_interval_count,
        "distinct_listing_count": record.distinct_listing_count,
        "builder_semantics_version": record.builder_semantics_version,
        "exclusion_summary": record.exclusion_summary,
        "source_fingerprints": record.source_fingerprints,
        "strategy_repo_commit_hash": record.strategy_repo_commit_hash,
    }
    memberships = [
        (
            uuid.UUID(record.universe_dataset_id),
            uuid.UUID(interval.listing_id),
            interval.valid_from,
            interval.valid_to_exclusive,
        )
        for interval in record.intervals
    ]
    try:
        insert_universe_dataset(db_url, header=header, memberships=memberships)
    except _WarehouseConflictError as exc:
        raise UniverseDatasetConflictError(str(exc)) from exc

    log.info(
        "universe_dataset %s published: definition=%s@%s intervals=%d listings=%d hash=%s",
        record.universe_dataset_id,
        record.definition_id,
        record.definition_version,
        record.member_interval_count,
        record.distinct_listing_count,
        record.membership_content_hash[:12],
    )


__all__ = [
    "UniverseDatasetConflictError",
    "UniverseDatasetRecord",
    "UniverseDatasetValidationError",
    "persist_universe_dataset",
    "prepare_dataset",
    "validate_intervals",
]
