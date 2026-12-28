"""GenerateUniverseDataset Task — orchestration, identity and refusal paths.

The Task is orchestration only, so these tests replace its three collaborators
(source read, persistence, git commit) and keep the real Definition catalog,
Builder, Domain Dataset and Writer validation in the path. The database round
trip is covered separately with PostgreSQL.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from nooshare_core.strategy.infrastructure.universe_source import (
    ListingFactSet,
    UniverseSourceError,
    source_fingerprint,
)
from nooshare_core.strategy.tasks import generate_universe_dataset as task
from nooshare_core.strategy.tasks.generate_universe_dataset import (
    GenerateUniverseDatasetRequest,
    UniversePreflightError,
    generate_universe_dataset,
)
from nooshare_core.strategy.universes.builder import ListingFact

START, END = date(2015, 1, 1), date(2025, 12, 31)
COMMIT = "a" * 40
SH = str(uuid.UUID(int=1))
BJ = str(uuid.UUID(int=2))
NO_DATE = str(uuid.UUID(int=3))


def _fact_set() -> ListingFactSet:
    facts = (
        ListingFact(SH, "stock", "sh", date(2010, 1, 4), None),
        ListingFact(BJ, "stock", "bj", date(2010, 1, 4), None),
        ListingFact(NO_DATE, "stock", "sh", None, None),
    )
    return ListingFactSet(
        facts=facts,
        fingerprint=source_fingerprint(facts, START, END),
    )


def _request(**overrides) -> GenerateUniverseDatasetRequest:
    values = {
        "definition_id": "a-share-common-stocks",
        "start_date": START,
        "end_date": END,
        "db_url": "postgresql://unused",
        "strategy_repo_commit_hash": COMMIT,
    }
    values.update(overrides)
    return GenerateUniverseDatasetRequest(**values)


@pytest.fixture
def published(monkeypatch):
    """Capture the published record instead of writing it."""
    captured: list = []
    monkeypatch.setattr(task, "read_listing_facts", lambda url, s, e: _fact_set())
    monkeypatch.setattr(
        task, "persist_universe_dataset", lambda url, record: captured.append(record)
    )
    return captured


def test_a_valid_request_publishes_one_complete_dataset(published):
    result = generate_universe_dataset(_request())

    assert len(published) == 1
    record = published[0]
    assert result.universe_dataset_id == record.universe_dataset_id
    assert result.membership_content_hash == record.membership_content_hash
    assert result.definition_id == "a-share-common-stocks"
    assert result.definition_version == "1"
    assert result.definition_sha256 == record.definition_sha256
    assert result.member_interval_count == 1
    assert result.distinct_listing_count == 1
    assert result.considered_listing_count == 3
    assert result.exclusion_summary == {
        "exchange_not_in_definition": 1,
        "missing_list_date": 1,
    }
    assert result.temporal_semantics == "valid_time"
    assert len(result.source_fingerprints) == 1
    assert result.strategy_repo_commit_hash == COMMIT


def test_the_same_source_twice_yields_a_new_id_and_the_same_content_hash(published):
    first = generate_universe_dataset(_request())
    second = generate_universe_dataset(_request())

    assert first.universe_dataset_id != second.universe_dataset_id
    assert first.membership_content_hash == second.membership_content_hash
    assert first.member_interval_count == second.member_interval_count
    assert first.distinct_listing_count == second.distinct_listing_count
    assert first.definition_sha256 == second.definition_sha256
    assert first.source_fingerprints[0]["content_hash"] == (
        second.source_fingerprints[0]["content_hash"]
    )


def test_an_explicit_dataset_id_is_honoured(published):
    dataset_id = str(uuid.UUID(int=42))
    result = generate_universe_dataset(_request(dataset_id=dataset_id))
    assert result.universe_dataset_id == dataset_id


def test_an_inverted_range_is_refused_before_reading_the_source(monkeypatch):
    def must_not_read(*args, **kwargs):
        raise AssertionError("the source must not be read for an invalid range")

    monkeypatch.setattr(task, "read_listing_facts", must_not_read)
    with pytest.raises(UniversePreflightError, match="after end_date"):
        generate_universe_dataset(
            _request(start_date=date(2025, 1, 1), end_date=date(2015, 1, 1))
        )


def test_an_unknown_definition_is_refused(monkeypatch):
    monkeypatch.setattr(
        task,
        "read_listing_facts",
        lambda *args: pytest.fail("source must not be read for an unknown definition"),
    )
    with pytest.raises(ValueError, match="unknown universe definition"):
        generate_universe_dataset(_request(definition_id="not-a-definition"))


def test_an_empty_result_is_refused_and_nothing_is_published(monkeypatch):
    published: list = []
    monkeypatch.setattr(
        task,
        "read_listing_facts",
        lambda url, s, e: ListingFactSet(
            facts=(ListingFact(BJ, "stock", "bj", date(2010, 1, 4), None),),
            fingerprint=source_fingerprint(
                (ListingFact(BJ, "stock", "bj", date(2010, 1, 4), None),), START, END
            ),
        ),
    )
    monkeypatch.setattr(
        task, "persist_universe_dataset", lambda url, record: published.append(record)
    )

    with pytest.raises(ValueError, match="empty UniverseDataset"):
        generate_universe_dataset(_request())
    assert published == []


def test_a_source_failure_propagates_and_nothing_is_published(monkeypatch):
    published: list = []

    def fail(url, start, end):
        raise UniverseSourceError("database is down")

    monkeypatch.setattr(task, "read_listing_facts", fail)
    monkeypatch.setattr(
        task, "persist_universe_dataset", lambda url, record: published.append(record)
    )
    with pytest.raises(UniverseSourceError, match="database is down"):
        generate_universe_dataset(_request())
    assert published == []


def test_a_malformed_dataset_id_is_refused_before_reading_the_source(monkeypatch):
    monkeypatch.setattr(
        task,
        "read_listing_facts",
        lambda *args: pytest.fail("source must not be read for an invalid dataset id"),
    )
    with pytest.raises(UniversePreflightError, match="must be a UUID"):
        generate_universe_dataset(_request(dataset_id="uds-test"))


# --- generating commit -----------------------------------------------------


def test_a_clean_checkout_supplies_the_commit(monkeypatch, published):
    monkeypatch.setattr(task, "repo_commit", lambda root: ("b" * 40, True))
    result = generate_universe_dataset(_request(strategy_repo_commit_hash=None))
    assert result.strategy_repo_commit_hash == "b" * 40


def test_a_dirty_checkout_is_refused_rather_than_recording_a_misleading_commit(
    monkeypatch,
):
    monkeypatch.setattr(task, "repo_commit", lambda root: ("b" * 40, False))
    monkeypatch.setattr(
        task,
        "read_listing_facts",
        lambda *args: pytest.fail("a dirty checkout must be refused before reading"),
    )
    with pytest.raises(UniversePreflightError, match="dirty"):
        generate_universe_dataset(_request(strategy_repo_commit_hash=None))


def test_a_checkout_without_git_requires_an_explicit_commit(monkeypatch):
    def no_git(root):
        raise RuntimeError("not a git repository")

    monkeypatch.setattr(task, "repo_commit", no_git)
    with pytest.raises(UniversePreflightError, match="pass strategy_repo_commit_hash"):
        generate_universe_dataset(_request(strategy_repo_commit_hash=None))
