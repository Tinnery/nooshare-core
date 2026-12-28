"""UniverseDataset Writer — validation, canonical form, header assembly.

Nothing here needs a database: the Writer's refusals must happen before a
connection is opened. The persistence path (single transaction, duplicate id,
rollback, reader round trip) is covered with real PostgreSQL in
``test_universe_dataset_persistence.py``.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from nooshare_core.strategy.infrastructure.universe_dataset_writer import (
    UniverseDatasetValidationError,
    prepare_dataset,
    validate_intervals,
)
from nooshare_core.strategy.universes.dataset import UniverseDataset
from nooshare_core.strategy.universes.definition import UniverseDefinition
from nooshare_core.strategy.universes.membership import MembershipInterval

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
DATASET_ID = str(uuid.UUID(int=99))
START, END = date(2015, 1, 1), date(2025, 12, 31)
COMMIT = "a" * 40
DEFINITION = UniverseDefinition(
    definition_id="test-universe",
    version="1",
    asset_classes=("stock",),
    exchanges=("sh", "sz"),
)


def _fingerprint(**overrides) -> dict:
    value = {
        "kind": "listing_source",
        "source_product": "market.listing",
        "fields": [
            "listing_id",
            "exchange_code",
            "asset_class",
            "list_date",
            "delist_date",
        ],
        "predicate": "market.listing WHERE ...",
        "requested_start": START.isoformat(),
        "requested_end": END.isoformat(),
        "row_count": 2,
        "content_hash": "b" * 64,
        "read_at": "2026-12-14T00:00:00+00:00",
    }
    value.update(overrides)
    return value


def _dataset(intervals=None, **overrides) -> UniverseDataset:
    values = {
        "dataset_id": DATASET_ID,
        "definition": DEFINITION,
        "start_date": START,
        "end_date": END,
        "intervals": tuple(
            intervals
            if intervals is not None
            else [
                MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
                MembershipInterval(L2, date(2018, 1, 1), None),
            ]
        ),
        "source_fingerprints": (_fingerprint(),),
        "strategy_repo_commit_hash": COMMIT,
    }
    values.update(overrides)
    return UniverseDataset(**values)


def _prepare(dataset=None):
    return prepare_dataset(
        dataset or _dataset(),
        builder_semantics_version="1",
        exclusion_summary={"exchange_not_in_definition": 3},
    )


# --- interval validation ---------------------------------------------------


def test_intervals_are_returned_in_canonical_order():
    intervals = [
        MembershipInterval(L2, date(2018, 1, 1), None),
        MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
    ]
    ordered = validate_intervals(intervals, START, END)
    assert [interval.listing_id for interval in ordered] == [L1, L2]


def test_overlapping_intervals_are_refused_by_the_writer_itself():
    intervals = [
        MembershipInterval(L1, date(2015, 1, 1), date(2020, 1, 1)),
        MembershipInterval(L1, date(2019, 1, 1), date(2022, 1, 1)),
    ]
    with pytest.raises(UniverseDatasetValidationError, match="overlapping membership"):
        validate_intervals(intervals, START, END)


def test_an_empty_interval_set_is_refused():
    with pytest.raises(UniverseDatasetValidationError, match="empty"):
        validate_intervals([], START, END)


def test_an_interval_outside_the_dataset_range_is_refused():
    with pytest.raises(UniverseDatasetValidationError, match="before the dataset range"):
        validate_intervals(
            [MembershipInterval(L1, date(2014, 12, 31), None)], START, END
        )
    with pytest.raises(UniverseDatasetValidationError, match="after the dataset range"):
        validate_intervals(
            [MembershipInterval(L1, date(2015, 1, 1), date(2026, 1, 2))], START, END
        )


def test_a_non_uuid_listing_is_refused_even_if_a_caller_tampered_the_interval():
    interval = MembershipInterval(L1, date(2015, 1, 1), None)
    object.__setattr__(interval, "listing_id", "sh600000")
    with pytest.raises(UniverseDatasetValidationError, match="Listing UUID"):
        validate_intervals([interval], START, END)


# --- header assembly -------------------------------------------------------


def test_prepare_dataset_assembles_identity_counts_and_hash():
    record = _prepare()
    assert record.universe_dataset_id == DATASET_ID
    assert record.definition_id == "test-universe"
    assert record.definition_version == "1"
    assert record.definition_sha256 == DEFINITION.definition_sha256()
    assert record.membership_content_hash == _dataset().membership_content_hash()
    assert record.member_interval_count == 2
    assert record.distinct_listing_count == 2
    assert record.builder_semantics_version == "1"
    assert record.exclusion_summary == {"exchange_not_in_definition": 3}
    assert record.intervals == _dataset().intervals


def test_the_content_hash_does_not_change_with_the_dataset_id_or_time():
    first = _prepare()
    other = _prepare(
        _dataset(
            dataset_id=str(uuid.UUID(int=123)),
            source_fingerprints=(_fingerprint(row_count=7, content_hash="c" * 64),),
        )
    )
    assert first.membership_content_hash == other.membership_content_hash
    assert first.universe_dataset_id != other.universe_dataset_id


def test_a_non_uuid_dataset_id_is_refused_because_the_warehouse_key_is_uuid():
    with pytest.raises(UniverseDatasetValidationError, match="must be a UUID"):
        _prepare(_dataset(dataset_id="uds-test"))


def test_a_placeholder_commit_is_refused():
    with pytest.raises(UniverseDatasetValidationError, match="git commit hash"):
        _prepare(_dataset(strategy_repo_commit_hash="test-commit"))


def test_a_dataset_without_source_evidence_is_refused():
    with pytest.raises(UniverseDatasetValidationError, match="source fingerprint"):
        _prepare(_dataset(source_fingerprints=()))


def test_a_fingerprint_without_a_real_digest_is_refused():
    with pytest.raises(UniverseDatasetValidationError, match="content_hash"):
        _prepare(_dataset(source_fingerprints=(_fingerprint(content_hash="short"),)))


def test_a_fingerprint_must_record_the_requested_range_and_row_count():
    with pytest.raises(UniverseDatasetValidationError, match="requested_start"):
        _prepare(_dataset(source_fingerprints=(_fingerprint(requested_start="yesterday"),)))
    with pytest.raises(UniverseDatasetValidationError, match="row_count"):
        _prepare(_dataset(source_fingerprints=(_fingerprint(row_count=-1),)))


def test_exclusion_summary_is_validated_and_canonically_ordered():
    record = prepare_dataset(
        _dataset(),
        builder_semantics_version="1",
        exclusion_summary={
            "missing_list_date": 25,
            "exchange_not_in_definition": 602,
            "asset_class_not_in_definition": 0,
        },
    )
    assert record.exclusion_summary == {
        "exchange_not_in_definition": 602,
        "missing_list_date": 25,
    }

    with pytest.raises(UniverseDatasetValidationError, match="non-negative integer"):
        prepare_dataset(
            _dataset(),
            builder_semantics_version="1",
            exclusion_summary={"missing_list_date": -1},
        )


def test_builder_semantics_version_is_required():
    with pytest.raises(UniverseDatasetValidationError, match="builder_semantics_version"):
        prepare_dataset(
            _dataset(), builder_semantics_version="", exclusion_summary={}
        )
