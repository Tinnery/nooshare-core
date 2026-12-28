"""Immutable Signal Dataset: ordering, content hash, identity, reader."""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION,
    InMemorySignalDatasetReader,
    SignalDataset,
    dataset_content_hash,
)

RUN = "srun-1"


def _sig(listing, d, action, score=None) -> Signal:
    return Signal(
        strategy_run_id=RUN,
        listing_id=listing,
        signal_date=d,
        action=action,
        score=score,
        reason="r",
    )


def test_content_hash_is_order_independent():
    a = _sig("X", date(2024, 1, 2), SignalAction.ENTRY)
    b = _sig("Y", date(2024, 1, 3), SignalAction.EXIT)
    assert dataset_content_hash([a, b]) == dataset_content_hash([b, a])


def test_dataset_of_sorts_canonically():
    a = _sig("X", date(2024, 1, 2), SignalAction.ENTRY)
    b = _sig("Y", date(2024, 1, 3), SignalAction.EXIT)
    ds = SignalDataset.of([b, a], strategy_run_id=RUN)
    assert [s.listing_id for s in ds.signals] == ["X", "Y"]
    assert ds.row_count == 2
    assert ds.schema_version == SIGNAL_DATASET_SCHEMA_VERSION


def test_dataset_rejects_foreign_strategy_run():
    foreign = Signal(
        strategy_run_id="other-run",
        listing_id="X",
        signal_date=date(2024, 1, 2),
        action=SignalAction.ENTRY,
    )
    with pytest.raises(ValueError):
        SignalDataset.of([foreign], strategy_run_id=RUN)


def test_signals_on_and_date_range_and_listings():
    sigs = [
        _sig("X", date(2024, 1, 2), SignalAction.ENTRY),
        _sig("X", date(2024, 1, 4), SignalAction.EXIT),
        _sig("Y", date(2024, 1, 3), SignalAction.ENTRY),
    ]
    ds = SignalDataset.of(sigs, strategy_run_id=RUN)
    assert len(ds.signals_on(date(2024, 1, 2))) == 1
    assert ds.date_range() == (date(2024, 1, 2), date(2024, 1, 4))
    assert set(ds.listing_ids()) == {"X", "Y"}


def test_content_hash_changes_with_content():
    base = SignalDataset.of([_sig("X", date(2024, 1, 2), SignalAction.ENTRY)], RUN)
    changed = SignalDataset.of([_sig("X", date(2024, 1, 2), SignalAction.EXIT)], RUN)
    assert base.content_hash() != changed.content_hash()


def test_in_memory_reader_roundtrip_and_unknown_id():
    ds = SignalDataset.of([_sig("X", date(2024, 1, 2), SignalAction.ENTRY)], RUN)
    reader = InMemorySignalDatasetReader(dataset=ds)
    assert reader.read(RUN) is ds
    with pytest.raises(KeyError):
        reader.read("nope")


# --- p0.v2 explicit selection snapshots -----------------------------------


def test_v1_rejects_selection_snapshots():
    from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

    with pytest.raises(ValueError, match="selection snapshots require"):
        SignalDataset.of(
            [],
            RUN,
            selections=(Selection(date(2024, 1, 2), "X", 1, 1.0),),
            decision_days=(date(2024, 1, 2),),
        )


def test_v2_requires_selection_rows_to_belong_to_a_decision_day():
    from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

    with pytest.raises(ValueError, match="not in decision_days"):
        SignalDataset.of(
            [],
            RUN,
            schema_version="p0.v2",
            selections=(Selection(date(2024, 1, 3), "X", 1, 1.0),),
            decision_days=(date(2024, 1, 2),),
        )


def test_v2_duplicate_listing_or_rank_is_rejected():
    from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

    day = date(2024, 1, 2)
    with pytest.raises(ValueError, match="duplicate listing"):
        SignalDataset.of(
            [],
            RUN,
            schema_version="p0.v2",
            selections=(
                Selection(day, "X", 1, 1.0),
                Selection(day, "X", 2, 0.5),
            ),
            decision_days=(day,),
        )
    with pytest.raises(ValueError, match="duplicate rank"):
        SignalDataset.of(
            [],
            RUN,
            schema_version="p0.v2",
            selections=(
                Selection(day, "X", 1, 1.0),
                Selection(day, "Y", 1, 0.5),
            ),
            decision_days=(day,),
        )


def test_v2_empty_decision_day_is_not_a_missing_row():
    from nooshare_core.backtest.historical_runtime.signal_dataset import (
        SIGNAL_DATASET_SCHEMA_VERSION_V2,
        Selection,
    )

    day = date(2024, 1, 2)
    empty = SignalDataset.of(
        [],
        RUN,
        schema_version=SIGNAL_DATASET_SCHEMA_VERSION_V2,
        decision_days=(day,),
    )
    selected = SignalDataset.of(
        [],
        RUN,
        schema_version=SIGNAL_DATASET_SCHEMA_VERSION_V2,
        selections=(Selection(day, "X", 1, 1.0),),
        decision_days=(day,),
    )

    assert empty.decision_days == (day,)
    assert empty.selection_row_count == 0
    assert empty.selection_on(day) == ()
    assert empty.date_range() == (day, day)
    assert empty.content_hash() != selected.content_hash()
    with pytest.raises(KeyError):
        empty.selection_on(date(2024, 1, 3))
