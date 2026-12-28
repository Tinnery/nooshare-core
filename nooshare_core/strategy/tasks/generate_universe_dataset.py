"""GenerateUniverseDataset — Strategy's research-sample use case.

One invocation, one immutable UniverseDataset:

    resolve Definition -> validate request -> read Listing Facts
      -> Build membership (pure domain) -> construct UniverseDataset
      -> validate/assemble header (Writer) -> publish in one transaction
      -> report identity, content hash, counts and source evidence

The Task orchestrates; it does not implement the Builder algorithm, write ORM
models, or define filtering policy. Source access is an adapter
(``infrastructure.universe_source``), membership is ``universes.builder``,
validation/header assembly is ``infrastructure.universe_dataset_writer``, and
the SQL publication is that same Writer.

Identity: a new ``dataset_id`` is generated per build. Re-running the same source
and range produces a different id but the same ``membership_content_hash`` —
identity and content are deliberately separate. The generating Git commit is
part of the header; because the schema has no verification column to mark a
dirty tree, the Task refuses to publish from one unless the caller supplies an
explicit commit (Source Export / CI), rather than recording a commit that does
not identify the code that ran.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from nooshare_core.strategy.contract.artifact import REPO_ROOT, repo_commit
from nooshare_core.strategy.infrastructure.universe_dataset_writer import (
    UniverseDatasetRecord,
    persist_universe_dataset,
    prepare_dataset,
)
from nooshare_core.strategy.infrastructure.universe_source import (
    ListingFactSet,
    read_listing_facts,
)
from nooshare_core.strategy.universes import catalog
from nooshare_core.strategy.universes.builder import BuildResult, build_membership
from nooshare_core.strategy.universes.dataset import TEMPORAL_SEMANTICS_VALID_TIME, UniverseDataset

_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")


class UniversePreflightError(ValueError):
    """The request was refused before anything was persisted."""


@dataclass(frozen=True)
class GenerateUniverseDatasetRequest:
    """Everything the CLI hands the Task — parsed, not interpreted."""

    definition_id: str
    start_date: date
    end_date: date
    db_url: str
    dataset_id: str | None = None
    strategy_repo_commit_hash: str | None = None


@dataclass(frozen=True)
class GenerateUniverseDatasetResult:
    """The published dataset's identity and the evidence behind it."""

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
    considered_listing_count: int
    builder_semantics_version: str
    exclusion_summary: Mapping[str, int]
    source_fingerprints: tuple[dict[str, Any], ...]
    strategy_repo_commit_hash: str

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable report — the CLI prints exactly this."""
        return {
            "universe_dataset_id": self.universe_dataset_id,
            "definition_id": self.definition_id,
            "definition_version": self.definition_version,
            "definition_sha256": self.definition_sha256,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "temporal_semantics": self.temporal_semantics,
            "membership_content_hash": self.membership_content_hash,
            "member_interval_count": self.member_interval_count,
            "distinct_listing_count": self.distinct_listing_count,
            "considered_listing_count": self.considered_listing_count,
            "builder_semantics_version": self.builder_semantics_version,
            "exclusion_summary": dict(self.exclusion_summary),
            "source_fingerprints": list(self.source_fingerprints),
            "strategy_repo_commit_hash": self.strategy_repo_commit_hash,
        }


def _resolve_commit(explicit: str | None) -> str:
    """Return a commit that can honestly be recorded as the generating source."""
    if explicit is not None:
        if not _COMMIT_RE.fullmatch(explicit):
            raise UniversePreflightError(
                "strategy_repo_commit_hash must be a real git commit hash, got "
                f"{explicit!r}"
            )
        return explicit

    try:
        head, clean = repo_commit(REPO_ROOT)
    except Exception as exc:  # noqa: BLE001 - no git checkout, no honest commit
        raise UniversePreflightError(
            "cannot read the Strategy git commit from this checkout "
            f"({exc}); pass strategy_repo_commit_hash explicitly when running "
            "from a Source Export"
        ) from None
    if not clean:
        raise UniversePreflightError(
            "the Strategy work tree is dirty, so HEAD does not identify the code "
            "that would generate this dataset; commit the changes or pass an "
            "explicit strategy_repo_commit_hash (Source Export)"
        )
    return head


def _validate_dataset_id(dataset_id: str | None) -> str:
    if dataset_id is None:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(dataset_id))
    except (TypeError, ValueError):
        raise UniversePreflightError(
            f"dataset_id {dataset_id!r} must be a UUID"
        ) from None


def generate_universe_dataset(
    request: GenerateUniverseDatasetRequest,
) -> GenerateUniverseDatasetResult:
    """Generate and publish one immutable UniverseDataset."""
    definition = catalog.resolve(request.definition_id)
    if request.start_date > request.end_date:
        raise UniversePreflightError(
            f"start_date {request.start_date} is after end_date {request.end_date}"
        )
    dataset_id = _validate_dataset_id(request.dataset_id)
    strategy_commit = _resolve_commit(request.strategy_repo_commit_hash)

    fact_set: ListingFactSet = read_listing_facts(
        request.db_url, request.start_date, request.end_date
    )
    build: BuildResult = build_membership(
        definition, fact_set.facts, request.start_date, request.end_date
    )

    dataset = UniverseDataset(
        dataset_id=dataset_id,
        definition=definition,
        start_date=request.start_date,
        end_date=request.end_date,
        intervals=build.intervals,
        source_fingerprints=(fact_set.fingerprint,),
        strategy_repo_commit_hash=strategy_commit,
        temporal_semantics=TEMPORAL_SEMANTICS_VALID_TIME,
    )
    record: UniverseDatasetRecord = prepare_dataset(
        dataset,
        builder_semantics_version=build.builder_semantics_version,
        exclusion_summary=build.exclusion_counts(),
    )
    persist_universe_dataset(request.db_url, record)

    return GenerateUniverseDatasetResult(
        universe_dataset_id=record.universe_dataset_id,
        definition_id=record.definition_id,
        definition_version=record.definition_version,
        definition_sha256=record.definition_sha256,
        start_date=record.start_date,
        end_date=record.end_date,
        temporal_semantics=record.temporal_semantics,
        membership_content_hash=record.membership_content_hash,
        member_interval_count=record.member_interval_count,
        distinct_listing_count=record.distinct_listing_count,
        considered_listing_count=build.considered_count,
        builder_semantics_version=record.builder_semantics_version,
        exclusion_summary=record.exclusion_summary,
        source_fingerprints=record.source_fingerprints,
        strategy_repo_commit_hash=record.strategy_repo_commit_hash,
    )


__all__ = [
    "GenerateUniverseDatasetRequest",
    "GenerateUniverseDatasetResult",
    "UniversePreflightError",
    "generate_universe_dataset",
]
