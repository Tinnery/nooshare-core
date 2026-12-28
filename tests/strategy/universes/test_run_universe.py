"""RunUniverse adapters: one run-time view, two very different samples.

The adapters are the boundary that keeps Backtest's static ``Universe`` (a load
set) from being mistaken for a UniverseDataset (a per-day membership rule). These
tests pin the difference explicitly:

  * the static adapter has no coverage and every listing is a member every day;
  * the dataset adapter answers from stored intervals and refuses dates outside
    its coverage instead of quietly returning an empty set;
  * both freeze a manifest that names their source honestly.

Task-level behaviour (warmup, feature reads, signal publication) is covered in
``tests/tasks/test_generate_signal_run.py``; this module only tests the view.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.universes import catalog as universe_catalog
from nooshare_core.strategy.universes.dataset import UniverseCoverageError, UniverseDataset
from nooshare_core.strategy.universes.membership import MembershipInterval
from nooshare_core.strategy.universes.run_universe import (
    DatasetRunUniverse,
    StaticRunUniverse,
    static_run_universe,
)

L1 = "6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40"
L2 = "6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a41"
START, END = date(2024, 1, 2), date(2024, 1, 31)
JOIN = date(2024, 1, 15)


def _dataset() -> UniverseDataset:
    return UniverseDataset(
        dataset_id="8ad7a4b6-8f9c-4d2a-9e1b-2c3d4e5f6a7b",
        definition=universe_catalog.A_SHARE_COMMON_STOCKS,
        start_date=START,
        end_date=END,
        intervals=(
            MembershipInterval(
                listing_id=L1,
                valid_from=START,
                valid_to_exclusive=END + timedelta(days=1),
            ),
            MembershipInterval(
                listing_id=L2,
                valid_from=JOIN,
                valid_to_exclusive=END + timedelta(days=1),
            ),
        ),
        source_fingerprints=(
            {
                "source_product": "market.listing",
                "row_count": 2,
            },
        ),
        strategy_repo_commit_hash="b" * 40,
    )


# --- legacy static ---------------------------------------------------------


def test_static_adapter_is_the_same_set_every_day():
    view = StaticRunUniverse(Universe.of([L2, L1]))
    assert view.all_listing_ids == tuple(sorted((L1, L2)))
    assert view.coverage is None
    assert view.coverage_contains(date(1990, 1, 1), date(2090, 1, 1)) is True
    assert view.members_on(START) == view.all_listing_ids
    assert view.members_on(END) == view.all_listing_ids
    assert view.contains(L1, START) is True
    assert view.contains("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a99", START) is False


def test_static_manifest_is_labelled_legacy_static():
    universe = Universe.of([L1, L2])
    manifest = StaticRunUniverse(universe).manifest()
    assert manifest["source"] == "legacy_static"
    assert manifest["listing_ids"] == list(universe.listing_ids)
    assert manifest["content_hash"] == universe.content_hash()
    assert manifest["tag"] == universe.tag()


def test_static_convenience_wrapper_matches_the_explicit_adapter():
    implicit = static_run_universe([L2, L1])
    explicit = StaticRunUniverse(Universe.of([L1, L2]))
    assert implicit.all_listing_ids == explicit.all_listing_ids
    assert implicit.manifest() == explicit.manifest()


def test_static_adapter_refuses_the_wrong_type():
    with pytest.raises(TypeError, match="Backtest's Universe"):
        StaticRunUniverse([L1])


# --- dataset ---------------------------------------------------------------


def test_dataset_adapter_answers_from_stored_intervals():
    view = DatasetRunUniverse(_dataset())
    assert view.all_listing_ids == (L1, L2)
    assert view.coverage == (START, END)
    assert view.coverage_contains(START, END) is True
    assert view.coverage_contains(START - timedelta(days=1), END) is False
    assert view.members_on(START) == (L1,)
    assert view.members_on(JOIN) == (L1, L2)
    assert view.contains(L2, JOIN - timedelta(days=1)) is False
    assert view.contains(L2, JOIN) is True


def test_dataset_adapter_refuses_dates_outside_coverage():
    view = DatasetRunUniverse(_dataset())
    with pytest.raises(UniverseCoverageError, match="outside the dataset coverage"):
        view.members_on(END + timedelta(days=1))
    with pytest.raises(UniverseCoverageError, match="outside the dataset coverage"):
        view.contains(L1, START - timedelta(days=1))


def test_dataset_manifest_freezes_the_research_sample_identity():
    dataset = _dataset()
    manifest = DatasetRunUniverse(dataset).manifest()
    assert manifest["source"] == "universe_dataset"
    assert manifest["universe_dataset_id"] == dataset.dataset_id
    assert manifest["definition_id"] == "a-share-common-stocks"
    assert manifest["definition_version"] == "1"
    assert manifest["definition_sha256"] == dataset.definition.definition_sha256()
    assert manifest["membership_content_hash"] == dataset.membership_content_hash()
    assert manifest["date_range"] == [START.isoformat(), END.isoformat()]
    assert manifest["listing_ids"] == [L1, L2]
    assert manifest["tag"] == (
        f"universe_dataset[2]:{dataset.membership_content_hash()[:16]}"
    )
    assert manifest["source_fingerprints"] == [dict(dataset.source_fingerprints[0])]
    assert manifest["strategy_repo_commit_hash"] == "b" * 40


def test_dataset_manifest_copies_fingerprints_instead_of_aliasing_them():
    dataset = _dataset()
    manifest = DatasetRunUniverse(dataset).manifest()
    manifest["source_fingerprints"][0]["row_count"] = 999
    assert dataset.source_fingerprints[0]["row_count"] == 2


def test_dataset_adapter_refuses_the_wrong_type():
    with pytest.raises(TypeError, match="UniverseDataset"):
        DatasetRunUniverse(object())
