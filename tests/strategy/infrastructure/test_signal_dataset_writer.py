"""Signal Dataset writer: validation, canonical order, hash agreement.

The writer is the last gate before publication, so these tests attack it
directly. A batch that is out of window, out of universe, duplicated,
unquantized, non-finite or owned by another run must be refused — not repaired on
the way in — and an accepted batch must hash to exactly what Backtest recomputes
when it reads the dataset back.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION,
    dataset_content_hash,
    sort_signals,
)
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    SIGNAL_DATASET_ORDERING,
    SignalValidationError,
    StrategyRunRecord,
    build_dataset_ref,
    signal_id,
    validate_identity,
    validate_signals,
)
from nooshare_core.strategy.universes import catalog as universe_catalog
from nooshare_core.strategy.universes.dataset import UniverseDataset
from nooshare_core.strategy.universes.membership import MembershipInterval
from nooshare_core.strategy.universes.run_universe import DatasetRunUniverse

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
FOREIGN = str(uuid.UUID(int=99))
RUN = "srun-writer"
START, END = date(2024, 1, 2), date(2024, 1, 10)


def _record(**overrides) -> StrategyRunRecord:
    universe = Universe.of([L1, L2])
    kwargs: dict = {
        "strategy_run_id": RUN,
        "plugin_id": "sma-cross",
        "plugin_version": "0.2.0",
        "strategy_repo_commit_hash": "a" * 40,
        "plugin_artifact_sha256": "b" * 64,
        "contract_version": "2",
        "identity_verification": "UNVERIFIED",
        "params": {"short_window": 5, "long_window": 20},
        "param_schema_version": "1",
        "universe_listing_ids": universe.listing_ids,
        "universe_content_hash": universe.content_hash(),
        "start_date": START,
        "end_date": END,
    }
    kwargs.update(overrides)
    return StrategyRunRecord(**kwargs)


def _signal(listing_id=L1, day=START, action=SignalAction.ENTRY, score=None, run=RUN):
    return Signal(run, listing_id, day, action, score, "reason")


def _dataset(
    *,
    start: date = START,
    end: date = END,
    intervals: tuple[MembershipInterval, ...] | None = None,
) -> UniverseDataset:
    """A two-listing dataset where L2 joins later than L1."""
    if intervals is None:
        intervals = (
            MembershipInterval(
                listing_id=L1, valid_from=start, valid_to_exclusive=end + timedelta(days=1)
            ),
            MembershipInterval(
                listing_id=L2,
                valid_from=date(2024, 1, 5),
                valid_to_exclusive=end + timedelta(days=1),
            ),
        )
    return UniverseDataset(
        dataset_id="8ad7a4b6-8f9c-4d2a-9e1b-2c3d4e5f6a7b",
        definition=universe_catalog.A_SHARE_COMMON_STOCKS,
        start_date=start,
        end_date=end,
        intervals=intervals,
        source_fingerprints=(
            {
                "kind": "listing_source",
                "source_product": "market.listing",
                "row_count": 2,
            },
        ),
        strategy_repo_commit_hash="a" * 40,
    )


def _dataset_record(dataset: UniverseDataset, **overrides) -> StrategyRunRecord:
    view = DatasetRunUniverse(dataset)
    kwargs: dict = {
        "universe_dataset_id": dataset.dataset_id,
        "universe_listing_ids": dataset.all_listing_ids,
        "universe_content_hash": dataset.membership_content_hash(),
        "universe_manifest": view.manifest(),
        "start_date": dataset.start_date,
        "end_date": dataset.end_date,
    }
    kwargs.update(overrides)
    return _record(**kwargs)


# --- identity --------------------------------------------------------------


def test_a_valid_identity_passes():
    validate_identity(_record())


def test_verified_requires_a_real_digest_and_commit():
    with pytest.raises(SignalValidationError, match="64-char lowercase hex"):
        validate_identity(
            _record(identity_verification="VERIFIED", plugin_artifact_sha256="test-sha256")
        )
    with pytest.raises(SignalValidationError, match="real git commit hash"):
        validate_identity(
            _record(identity_verification="VERIFIED", strategy_repo_commit_hash="test-commit")
        )
    with pytest.raises(SignalValidationError, match="real contract_version"):
        validate_identity(_record(identity_verification="VERIFIED", contract_version="unknown"))


def test_verified_with_real_identity_is_accepted():
    validate_identity(_record(identity_verification="VERIFIED"))


def test_missing_identity_fields_are_refused():
    for field, value in (
        ("strategy_repo_commit_hash", ""),
        ("plugin_artifact_sha256", ""),
        ("contract_version", ""),
    ):
        with pytest.raises(SignalValidationError, match="mandatory"):
            validate_identity(_record(**{field: value}))


def test_an_unknown_verification_value_is_refused():
    with pytest.raises(SignalValidationError, match="identity_verification must be"):
        validate_identity(_record(identity_verification="MAYBE"))


def test_universe_evidence_is_required():
    with pytest.raises(SignalValidationError, match="non-empty universe"):
        validate_identity(_record(universe_listing_ids=(), universe_content_hash="b" * 64))
    with pytest.raises(SignalValidationError, match="real 64-char digest"):
        validate_identity(_record(universe_content_hash="universe[2]:abcd"))


def test_an_inverted_window_is_refused():
    with pytest.raises(SignalValidationError, match="after end_date"):
        validate_identity(_record(start_date=END, end_date=START))


def test_a_dataset_run_must_freeze_a_consistent_manifest():
    dataset = _dataset()
    record = _dataset_record(dataset)
    validate_identity(record)

    with pytest.raises(SignalValidationError, match="must freeze universe_manifest.source"):
        validate_identity(_dataset_record(dataset, universe_manifest={}))
    with pytest.raises(SignalValidationError, match="does not match"):
        validate_identity(_dataset_record(dataset, universe_content_hash="c" * 64))
    with pytest.raises(SignalValidationError, match="must be a UUID"):
        validate_identity(
            _dataset_record(dataset, universe_dataset_id="not-a-uuid")
        )
    with pytest.raises(SignalValidationError, match="definition_sha256"):
        validate_identity(
            _dataset_record(
                dataset,
                universe_manifest={
                    **DatasetRunUniverse(dataset).manifest(),
                    "definition_sha256": "not-a-digest",
                },
            )
        )


def test_a_static_run_manifest_must_say_legacy_static():
    manifest = {
        "source": "universe_dataset",
        "listing_ids": [L1, L2],
        "content_hash": Universe.of([L1, L2]).content_hash(),
    }
    with pytest.raises(SignalValidationError, match="legacy_static"):
        validate_identity(_record(universe_manifest=manifest))


# --- signal batch validation ----------------------------------------------


def test_an_accepted_batch_is_canonically_ordered():
    record = _record()
    shuffled = [
        _signal(L2, END, SignalAction.EXIT),
        _signal(L1, START, SignalAction.ENTRY),
        _signal(L2, START, SignalAction.ENTRY),
        _signal(L1, END, SignalAction.ENTRY),
    ]
    ordered = validate_signals(shuffled, record)
    assert [(s.signal_date, s.listing_id, s.action) for s in ordered] == [
        (START, L1, SignalAction.ENTRY),
        (START, L2, SignalAction.ENTRY),
        (END, L1, SignalAction.ENTRY),
        (END, L2, SignalAction.EXIT),
    ]


def test_an_empty_batch_is_publishable():
    """No signals is a real research outcome, not a failure."""
    ordered = validate_signals([], _record())
    assert ordered == ()
    ref = build_dataset_ref(ordered, _record())
    assert ref.row_count == 0
    assert ref.first_signal_date is None and ref.last_signal_date is None


def test_a_foreign_listing_is_refused():
    with pytest.raises(SignalValidationError, match="not in the run universe"):
        validate_signals([_signal(FOREIGN)], _record())


def test_signals_outside_the_output_window_are_refused():
    record = _record()
    with pytest.raises(SignalValidationError, match="outside the output window"):
        validate_signals([_signal(day=date(2024, 1, 1))], record)
    with pytest.raises(SignalValidationError, match="outside the output window"):
        validate_signals([_signal(day=date(2024, 1, 11))], record)


def test_a_duplicate_signal_is_refused():
    with pytest.raises(SignalValidationError, match="duplicate signal"):
        validate_signals([_signal(), _signal()], _record())


def test_another_runs_signal_is_refused():
    with pytest.raises(SignalValidationError, match="belongs to run"):
        validate_signals([_signal(run="srun-other")], _record())


def test_an_unquantized_score_is_refused():
    with pytest.raises(SignalValidationError, match="not quantized"):
        validate_signals([_signal(score=1.0 / 3.0)], _record())


def test_a_quantized_score_is_accepted():
    ordered = validate_signals([_signal(score=round(1.0 / 3.0, 8))], _record())
    assert ordered[0].score == round(1.0 / 3.0, 8)


def test_a_dataset_run_cannot_publish_without_its_membership_view():
    dataset = _dataset()
    with pytest.raises(SignalValidationError, match="must validate signals against"):
        validate_signals([_signal(L1)], _dataset_record(dataset))


def test_a_signal_on_a_non_member_day_is_refused():
    dataset = _dataset()
    view = DatasetRunUniverse(dataset)
    record = _dataset_record(dataset)

    # L2 joins on Jan 5; a Jan 2 signal for it would silently use the union as
    # if it were that day's sample.
    with pytest.raises(SignalValidationError, match="not a member of the universe on"):
        validate_signals([_signal(L2, START)], record, universe=view)

    # The whole batch is refused: the valid L1 signal is not published alone.
    with pytest.raises(SignalValidationError, match="not a member of the universe on"):
        validate_signals(
            [_signal(L1, START), _signal(L2, START)], record, universe=view
        )

    accepted = validate_signals(
        [_signal(L1, START), _signal(L2, date(2024, 1, 5))], record, universe=view
    )
    assert len(accepted) == 2


def test_a_signal_outside_dataset_coverage_is_refused():
    dataset = _dataset(start=START, end=date(2024, 1, 5))
    view = DatasetRunUniverse(dataset)
    # The record's window is wider than the artifact; the writer must not trust
    # the record's dates to prove coverage.
    record = _dataset_record(dataset, end_date=END)
    with pytest.raises(SignalValidationError, match="outside the universe coverage"):
        validate_signals([_signal(L1, END)], record, universe=view)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_score_is_refused(bad):
    with pytest.raises(SignalValidationError, match="not finite"):
        validate_signals([_signal(score=bad)], _record())


def test_all_problems_are_reported_not_just_the_first():
    record = _record()
    with pytest.raises(SignalValidationError) as excinfo:
        validate_signals(
            [_signal(FOREIGN), _signal(day=date(2024, 2, 1)), _signal(score=math.pi)],
            record,
        )
    message = str(excinfo.value)
    assert "3 signal problem(s)" in message
    assert "not in the run universe" in message
    assert "outside the output window" in message
    assert "not quantized" in message


# --- dataset identity ------------------------------------------------------


def test_the_hash_is_the_one_backtest_recomputes():
    record = _record()
    signals = [
        _signal(L1, START, SignalAction.ENTRY),
        _signal(L2, date(2024, 1, 5), SignalAction.ENTRY, score=2.5),
        _signal(L1, END, SignalAction.EXIT),
    ]
    ordered = validate_signals(signals, record)
    ref = build_dataset_ref(ordered, record)

    assert ref.content_hash == dataset_content_hash(signals)
    assert ref.content_hash == dataset_content_hash(list(reversed(signals)))
    assert ref.schema_version == SIGNAL_DATASET_SCHEMA_VERSION
    assert ref.ordering == SIGNAL_DATASET_ORDERING == "signal_date,listing_id,action"
    assert ref.row_count == 3
    assert ref.entry_count == 2 and ref.exit_count == 1
    assert ref.listing_ids == (L1, L2)
    assert ref.first_signal_date == START and ref.last_signal_date == END
    # the ordered batch is exactly what the shared sorter produces
    assert list(ordered) == list(sort_signals(signals))


def test_signal_ids_are_deterministic_and_padded():
    assert signal_id(RUN, 0) == f"{RUN}:000000"
    assert signal_id(RUN, 42) == f"{RUN}:000042"
    assert signal_id(RUN, 1) != signal_id("srun-other", 1)


def test_started_now_is_timezone_aware():
    from nooshare_core.strategy.infrastructure.signal_dataset_writer import started_now

    assert started_now().tzinfo is not None
    assert started_now() <= datetime.now(UTC)
