"""Signal Dataset writer — validation, canonical order, publication contract.

Two responsibilities, kept apart from the SQL that lives in
``infrastructure.lab_persistence``:

  * validate a batch of Signals *before* anything is written, so a run cannot
    publish rows it would later have to retract: run identity, output window,
    universe membership, action domain, score scale, duplicates;
  * reduce the batch to the canonical order and content hash that Backtest
    recomputes at read time.

The hash and ordering come from ``nooshare_core.backtest.historical_runtime.
signal_dataset`` — the single shared definition — so cross-repo agreement holds
by construction rather than by convention (the only allowed dependency direction
is strategy -> backtest).

Immutability: a published StrategyRun is never updated. Re-running produces a new
``strategy_run_id``; republishing an existing one is refused by the persistence
layer, and the row INSERTs are conflict-inert so a partial retry cannot mutate a
frozen dataset.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION,
    SIGNAL_DATASET_SCHEMA_VERSION_V2,
    Selection,
    dataset_content_hash,
    sort_signals,
)
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.theses.thesis import quantize_score
from nooshare_core.strategy.universes.run_universe import (
    RunUniverse,
    StaticRunUniverse,
)

SIGNAL_DATASET_ORDERING = "signal_date,listing_id,action"
"""The deterministic order the dataset is stored and hashed in."""

ALLOWED_ACTIONS = (SignalAction.ENTRY, SignalAction.EXIT, SignalAction.HOLD)
"""Matches the ``signal_type`` CHECK on ``strategy_lab.signal_dataset``."""

# Same shapes the database CHECK enforces (warehouse revision 0009): a VERIFIED
# identity must look like a real digest and a real commit, never a placeholder.
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")

VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"


class SignalValidationError(ValueError):
    """A batch of Signals cannot be published as a Signal Dataset."""


@dataclass(frozen=True)
class StrategyRunRecord:
    """Everything one immutable StrategyRun records, frozen before publication."""

    strategy_run_id: str
    plugin_id: str
    plugin_version: str
    strategy_repo_commit_hash: str
    plugin_artifact_sha256: str
    contract_version: str
    identity_verification: str
    params: dict[str, Any]
    param_schema_version: str
    universe_listing_ids: tuple[str, ...]
    universe_content_hash: str
    start_date: date
    end_date: date
    input_fingerprints: tuple[dict[str, Any], ...] = ()
    universe_dataset_id: str | None = None
    universe_manifest: dict[str, Any] = field(default_factory=dict)
    decision_cadence: str = "daily"
    resolution: str = "daily"
    price_convention: str = "hfq"
    exit_policy: str | None = None
    warmup_days: int = 0
    backtest_runtime_version: str | None = None
    result_summary: dict[str, Any] = field(default_factory=dict)
    started_at: datetime | None = None
    experiment_id: str | None = None
    variant_id: str | None = None


@dataclass(frozen=True)
class SignalDatasetRef:
    """The published dataset's identity — what a consumer needs to re-verify it."""

    strategy_run_id: str
    schema_version: str
    content_hash: str
    row_count: int
    ordering: str
    entry_count: int
    exit_count: int
    listing_ids: tuple[str, ...]
    first_signal_date: date | None
    last_signal_date: date | None
    selection_row_count: int = 0
    decision_day_count: int = 0


def validate_identity(record: StrategyRunRecord) -> None:
    """Check the source-identity fields before they reach the database.

    The database enforces the same rule (warehouse revision 0009); checking here
    first makes the failure legible instead of a CHECK violation. A
    caller-supplied string can never earn VERIFIED — only a real artifact digest
    plus a real commit can, and ``contract.artifact.resolve_run_identity`` is
    what decides that.
    """
    if not record.strategy_run_id.strip():
        raise SignalValidationError("strategy_run_id is required")
    for name, value in (
        ("strategy_repo_commit_hash", record.strategy_repo_commit_hash),
        ("plugin_artifact_sha256", record.plugin_artifact_sha256),
        ("contract_version", record.contract_version),
    ):
        if not value:
            raise SignalValidationError(f"StrategyRun identity field {name} is mandatory")
    if record.identity_verification not in (VERIFIED, UNVERIFIED):
        raise SignalValidationError(
            f"identity_verification must be {VERIFIED} or {UNVERIFIED}, "
            f"got {record.identity_verification!r}"
        )
    if record.identity_verification == VERIFIED:
        if not _SHA256_RE.fullmatch(record.plugin_artifact_sha256):
            raise SignalValidationError(
                f"{VERIFIED} requires a real 64-char lowercase hex artifact digest, "
                f"got {record.plugin_artifact_sha256!r}"
            )
        if not _COMMIT_RE.fullmatch(record.strategy_repo_commit_hash):
            raise SignalValidationError(
                f"{VERIFIED} requires a real git commit hash, "
                f"got {record.strategy_repo_commit_hash!r}"
            )
        if record.contract_version == "unknown":
            raise SignalValidationError(
                f"{VERIFIED} requires a real contract_version"
            )
    if not record.universe_listing_ids:
        raise SignalValidationError("a StrategyRun needs a non-empty universe")
    if not _SHA256_RE.fullmatch(record.universe_content_hash or ""):
        raise SignalValidationError(
            "universe_content_hash must be a real 64-char digest, not a label"
        )
    if record.start_date > record.end_date:
        raise SignalValidationError(
            f"start_date {record.start_date} is after end_date {record.end_date}"
        )
    _validate_universe_identity(record)


def _validate_universe_identity(record: StrategyRunRecord) -> None:
    """The frozen Universe identity must agree with the record it describes.

    A dataset run without its manifest would publish a StrategyRun that cannot
    answer "which research sample produced this?", so it is refused here rather
    than left to the database (which stores JSON but cannot check semantics).
    """
    manifest = record.universe_manifest
    if not isinstance(manifest, dict):
        raise SignalValidationError("universe_manifest must be a mapping")

    if record.universe_dataset_id is not None:
        try:
            uuid.UUID(record.universe_dataset_id)
        except (TypeError, ValueError):
            raise SignalValidationError(
                "universe_dataset_id must be a UUID, got "
                f"{record.universe_dataset_id!r}"
            ) from None
        if manifest.get("source") != "universe_dataset":
            raise SignalValidationError(
                "a UniverseDataset run must freeze universe_manifest.source="
                "'universe_dataset'"
            )
        if manifest.get("universe_dataset_id") != record.universe_dataset_id:
            raise SignalValidationError(
                "universe_manifest.universe_dataset_id does not match the record"
            )
        if manifest.get("membership_content_hash") != record.universe_content_hash:
            raise SignalValidationError(
                "universe_manifest.membership_content_hash does not match "
                "universe_content_hash"
            )
        for name in ("definition_id", "definition_version"):
            value = manifest.get(name)
            if not isinstance(value, str) or not value:
                raise SignalValidationError(
                    f"universe_manifest.{name} must be a non-empty string"
                )
        if not _SHA256_RE.fullmatch(str(manifest.get("definition_sha256", ""))):
            raise SignalValidationError(
                "universe_manifest.definition_sha256 must be a real 64-char digest"
            )
    elif manifest:
        if manifest.get("source") != "legacy_static":
            raise SignalValidationError(
                "a run without universe_dataset_id must be labelled "
                "universe_manifest.source='legacy_static'"
            )
        if manifest.get("content_hash") != record.universe_content_hash:
            raise SignalValidationError(
                "legacy_static manifest content_hash does not match the record"
            )

    if manifest and tuple(manifest.get("listing_ids", ())) != record.universe_listing_ids:
        raise SignalValidationError(
            "universe_manifest.listing_ids does not match universe_listing_ids"
        )


def _validate_selection_contract(
    signals: Sequence[Signal],
    selections: Sequence[Selection],
    decision_days: Sequence[date],
    record: StrategyRunRecord,
    universe: RunUniverse,
) -> None:
    """A v2 dataset must make every decision day and target set explicit.

    ENTRY is only valid for a newly selected name; EXIT only for a name removed
    from the target. A retained name needs no event because its membership is in
    the selection snapshot. Missing rows are never interpreted here.
    """
    problems: list[str] = []
    days = tuple(sorted(set(decision_days)))
    if len(days) != len(decision_days):
        problems.append("decision_days contains duplicates")
    day_set = set(days)
    for day in days:
        if not record.start_date <= day <= record.end_date:
            problems.append(f"decision day {day} is outside the output window")
        if not universe.coverage_contains(day, day):
            problems.append(f"decision day {day} is outside the universe coverage")

    by_day: dict[date, list[Selection]] = {}
    for selection in selections:
        if not record.start_date <= selection.signal_date <= record.end_date:
            problems.append(f"selection date {selection.signal_date} is outside the output window")
        if selection.signal_date not in day_set:
            problems.append(f"selection for {selection.signal_date} has no decision day")
        if not universe.contains(selection.listing_id, selection.signal_date):
            problems.append(
                f"selection {selection.listing_id} is not a universe member on "
                f"{selection.signal_date}"
            )
        try:
            uuid.UUID(selection.listing_id)
        except (TypeError, ValueError):
            problems.append(f"selection listing {selection.listing_id!r} is not a UUID")
        if selection.rank < 1:
            problems.append(f"selection rank must be positive, got {selection.rank}")
        if selection.score is not None:
            if not math.isfinite(selection.score):
                problems.append(f"selection score for {selection.listing_id} is not finite")
            elif selection.score != quantize_score(selection.score):
                problems.append(f"selection score {selection.score!r} is not quantized")
        by_day.setdefault(selection.signal_date, []).append(selection)

    members_by_day: dict[date, set[str]] = {}
    for day in days:
        rows = by_day.get(day, [])
        listings = [row.listing_id for row in rows]
        ranks = [row.rank for row in rows]
        if len(set(listings)) != len(listings):
            problems.append(f"duplicate listing in selection for {day}")
        if len(set(ranks)) != len(ranks) or sorted(ranks) != list(range(1, len(ranks) + 1)):
            problems.append(f"selection ranks for {day} must be contiguous from 1")
        members_by_day[day] = set(listings)

    for signal in signals:
        members = members_by_day.get(signal.signal_date)
        if members is None:
            problems.append(
                f"signal {signal.action.value} for {signal.listing_id} on "
                f"{signal.signal_date} has no selection snapshot"
            )
            continue
        if signal.action == SignalAction.ENTRY and signal.listing_id not in members:
            problems.append(
                f"ENTRY for {signal.listing_id} on {signal.signal_date} is not in "
                "that day's target set"
            )
        if signal.action == SignalAction.EXIT and signal.listing_id in members:
            problems.append(
                f"EXIT for {signal.listing_id} on {signal.signal_date} is still in "
                "that day's target set"
            )

    if problems:
        unique = list(dict.fromkeys(problems))
        raise SignalValidationError(
            f"{len(problems)} selection/signal contract problem(s) refused publication: "
            + "; ".join(unique[:10])
        )


def validate_signals(
    signals: Iterable[Signal],
    record: StrategyRunRecord,
    universe: RunUniverse | None = None,
    *,
    selections: Sequence[Selection] = (),
    decision_days: Sequence[date] = (),
) -> tuple[Signal, ...]:
    """Validate a batch against its run, then return it in canonical order.

    Every rule here is a reason to refuse publication, not to repair the batch:
    a signal outside the output window means warmup leaked into the dataset, a
    listing outside the universe means the thesis invented scope, and a signal
    dated on a day the listing was not a member means the thesis used the union
    as if it were that day's sample.

    ``universe`` is the same run-time view the Task handed the Thesis. For a
    legacy static run it may be omitted, and the record's listing set is used
    (every day is a member). A UniverseDataset run must supply it: without the
    membership intervals there is no way to check the signal date, so publishing
    would be an unchecked claim.
    """
    if universe is None:
        if record.universe_dataset_id is not None:
            raise SignalValidationError(
                "a UniverseDataset run must validate signals against its membership "
                "view; refusing to publish without a per-day membership check"
            )
        universe = StaticRunUniverse(Universe.of(record.universe_listing_ids))

    union = set(universe.all_listing_ids)
    seen: set[tuple[date, str, str]] = set()
    problems: list[str] = []
    batch: list[Signal] = []

    for signal in signals:
        key = (signal.signal_date, signal.listing_id, signal.action.value)
        if signal.strategy_run_id != record.strategy_run_id:
            problems.append(
                f"signal belongs to run {signal.strategy_run_id!r}, not "
                f"{record.strategy_run_id!r}"
            )
        if signal.listing_id not in union:
            problems.append(f"listing {signal.listing_id} is not in the run universe")
        if not record.start_date <= signal.signal_date <= record.end_date:
            problems.append(
                f"signal dated {signal.signal_date} is outside the output window "
                f"[{record.start_date}, {record.end_date}]"
            )
        elif not universe.coverage_contains(signal.signal_date, signal.signal_date):
            problems.append(
                f"signal dated {signal.signal_date} is outside the universe coverage"
            )
        elif signal.listing_id in union and not universe.contains(
            signal.listing_id, signal.signal_date
        ):
            problems.append(
                f"listing {signal.listing_id} is not a member of the universe on "
                f"{signal.signal_date}"
            )
        if signal.action not in ALLOWED_ACTIONS:
            problems.append(f"unsupported signal action {signal.action!r}")
        if signal.score is not None:
            if not math.isfinite(signal.score):
                problems.append(f"score for {signal.listing_id} is not finite")
            elif signal.score != quantize_score(signal.score):
                problems.append(
                    f"score {signal.score!r} for {signal.listing_id} is not quantized "
                    "to NUMERIC(20,8); build signals with quantize_score()"
                )
        if key in seen:
            problems.append(
                f"duplicate signal {signal.action.value} for {signal.listing_id} "
                f"on {signal.signal_date}"
            )
        seen.add(key)
        batch.append(signal)

    if problems:
        unique = list(dict.fromkeys(problems))
        raise SignalValidationError(
            f"{len(problems)} signal problem(s) refused publication: "
            + "; ".join(unique[:10])
        )

    if selections or decision_days:
        _validate_selection_contract(batch, selections, decision_days, record, universe)
    return sort_signals(batch)


def build_dataset_ref(
    ordered: Sequence[Signal],
    record: StrategyRunRecord,
    *,
    selections: Sequence[Selection] = (),
    decision_days: Sequence[date] = (),
) -> SignalDatasetRef:
    """Summarise a validated batch, including an optional selection snapshot."""
    signal_dates = [signal.signal_date for signal in ordered]
    listings: dict[str, None] = {}
    for signal in ordered:
        listings.setdefault(signal.listing_id, None)
    for selection in selections:
        listings.setdefault(selection.listing_id, None)
    schema_version = (
        SIGNAL_DATASET_SCHEMA_VERSION_V2
        if decision_days or selections
        else SIGNAL_DATASET_SCHEMA_VERSION
    )
    return SignalDatasetRef(
        strategy_run_id=record.strategy_run_id,
        schema_version=schema_version,
        content_hash=dataset_content_hash(ordered, selections, decision_days),
        row_count=len(ordered),
        ordering=SIGNAL_DATASET_ORDERING,
        entry_count=sum(1 for s in ordered if s.action == SignalAction.ENTRY),
        exit_count=sum(1 for s in ordered if s.action == SignalAction.EXIT),
        listing_ids=tuple(listings),
        first_signal_date=min(signal_dates) if signal_dates else None,
        last_signal_date=max(signal_dates) if signal_dates else None,
        selection_row_count=len(selections),
        decision_day_count=len(decision_days),
    )


def signal_id(strategy_run_id: str, ordinal: int) -> str:
    """Deterministic per-run signal identity: stable for a given ordering."""
    return f"{strategy_run_id}:{ordinal:06d}"


def started_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "ALLOWED_ACTIONS",
    "SIGNAL_DATASET_ORDERING",
    "UNVERIFIED",
    "VERIFIED",
    "SignalDatasetRef",
    "SignalValidationError",
    "StrategyRunRecord",
    "build_dataset_ref",
    "signal_id",
    "started_now",
    "validate_identity",
    "validate_signals",
]
