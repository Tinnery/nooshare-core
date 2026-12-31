"""Batch publication contract for immutable StrategyRun rows."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from nooshare_core.warehouse.repositories.strategy.signal_runs import (
    publish_strategy_run_rows,
)


def _publication_payload():
    run_id = "srun-batch-test"
    listing_a = uuid.UUID("00000000-0000-0000-0000-000000000001")
    listing_b = uuid.UUID("00000000-0000-0000-0000-000000000002")
    run = {
        "strategy_run_id": run_id,
        "experiment_id": uuid.UUID("00000000-0000-0000-0000-000000000011"),
        "variant_id": uuid.UUID("00000000-0000-0000-0000-000000000012"),
        "plugin_id": "zscore-topn",
        "plugin_version": "0.1.0",
        "strategy_repo_commit_hash": "a" * 40,
        "plugin_artifact_sha256": "b" * 64,
        "contract_version": "1.0.0",
        "identity_verification": {},
        "params": {},
        "param_schema_version": "1",
        "universe_payload": {},
        "universe_dataset_id": None,
        "decision_cadence": "daily",
        "resolution": "1d",
        "price_convention": "hfq",
        "backtest_runtime_version": "1.0.0",
        "input_fingerprints": [],
        "dataset_schema_version": "1",
        "dataset_content_hash": "c" * 64,
        "dataset_row_count": 3,
        "dataset_ordering": "signal_date,listing_id",
        "summary": {},
        "started_at": datetime(2026, 12, 31, tzinfo=timezone.utc),
    }
    selection_days = [
        (run_id, date(2023, 1, 3), 2),
        (run_id, date(2023, 1, 4), 1),
    ]
    selections = [
        (run_id, date(2023, 1, 3), listing_a, 1, 2.5),
        (run_id, date(2023, 1, 3), listing_b, 2, 2.2),
        (run_id, date(2023, 1, 4), listing_a, 1, 2.8),
    ]
    signals = [
        (run_id, f"signal-{i}", listing_a, date(2023, 1, 3), "ENTRY", 2.5, "test", "1", i)
        for i in range(3)
    ]
    return run, selection_days, selections, signals


def _mock_connection():
    connection = MagicMock()
    cursor = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    cursor.execute.return_value.fetchone.return_value = None
    return connection, cursor


def test_strategy_run_rows_use_three_batches_and_one_commit():
    run, selection_days, selections, signals = _publication_payload()
    connection, cursor = _mock_connection()

    with patch(
        "nooshare_core.warehouse.repositories.strategy.signal_runs.psycopg.connect",
        return_value=connection,
    ):
        publish_strategy_run_rows(
            "postgresql://test",
            run=run,
            selection_days=selection_days,
            selections=selections,
            signals=signals,
        )

    assert cursor.executemany.call_count == 3
    assert cursor.executemany.call_args_list[0].args[1] == selection_days
    assert cursor.executemany.call_args_list[1].args[1] == selections
    assert cursor.executemany.call_args_list[2].args[1] == signals
    assert connection.commit.call_count == 1


def test_empty_datasets_skip_empty_batches_but_still_publish_run():
    run, _, _, _ = _publication_payload()
    connection, cursor = _mock_connection()

    with patch(
        "nooshare_core.warehouse.repositories.strategy.signal_runs.psycopg.connect",
        return_value=connection,
    ):
        publish_strategy_run_rows(
            "postgresql://test",
            run=run,
            selection_days=[],
            selections=[],
            signals=[],
        )

    assert cursor.executemany.call_count == 0
    assert connection.commit.call_count == 1


def test_batch_failure_never_commits_partial_strategy_run():
    run, selection_days, selections, signals = _publication_payload()
    connection, cursor = _mock_connection()
    cursor.executemany.side_effect = [None, RuntimeError("batch failed")]

    with patch(
        "nooshare_core.warehouse.repositories.strategy.signal_runs.psycopg.connect",
        return_value=connection,
    ):
        with pytest.raises(RuntimeError, match="batch failed"):
            publish_strategy_run_rows(
                "postgresql://test",
                run=run,
                selection_days=selection_days,
                selections=selections,
                signals=signals,
            )

    connection.commit.assert_not_called()
