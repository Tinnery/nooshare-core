"""BacktestRunner: full consumption loop, dual identity, preflight, no-lookahead."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction, StrategyRunRef
from nooshare_core.backtest.historical_runtime.runner import PreflightError
from tests.backtest.builders.validated_test_runners import FixtureBacktestRunner
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION,
    SignalDataset,
)

LISTING = "000001.SZ"
SRUN = "srun-1"
BTRUN = "btrun-1"


def _sig(action, d) -> Signal:
    return Signal(strategy_run_id=SRUN, listing_id=LISTING, signal_date=d, action=action)


def _runner(five_day_clock) -> BacktestRunner:
    return FixtureBacktestRunner(
        clock=five_day_clock,
        listing_id=LISTING,
        initial_cash=Decimal("100000"),
        backtest_run_id=BTRUN,
    )


def test_runner_end_to_end_consumption(five_day_clock):
    # ENTRY decided 01-02 -> fills 01-03 open=10 ; EXIT decided 01-04 -> fills 01-05 open=12
    ds = SignalDataset.of(
        [_sig(SignalAction.ENTRY, date(2024, 1, 2)), _sig(SignalAction.EXIT, date(2024, 1, 4))],
        strategy_run_id=SRUN,
    )
    manifest = _runner(five_day_clock).run(ds, date(2024, 1, 2), date(2024, 1, 8))
    assert manifest.signal_count == 2
    assert manifest.order_count == 2
    assert manifest.fill_count == 2
    assert manifest.rejected_count == 0
    assert manifest.final_cash == Decimal("100200")
    assert manifest.final_equity == Decimal("100200")
    assert manifest.final_positions == {}


def test_runner_records_dual_identity(five_day_clock):
    ds = SignalDataset.of([_sig(SignalAction.ENTRY, date(2024, 1, 2))], strategy_run_id=SRUN)
    manifest = _runner(five_day_clock).run(ds, date(2024, 1, 2), date(2024, 1, 8))
    # Two distinct identities (Run Identity V2)
    assert manifest.backtest_run_id == BTRUN
    assert manifest.strategy_run_ref.strategy_run_id == SRUN
    assert manifest.backtest_run_id != manifest.strategy_run_ref.strategy_run_id
    assert manifest.strategy_run_ref.schema_version == SIGNAL_DATASET_SCHEMA_VERSION
    assert manifest.strategy_run_ref.content_hash == ds.content_hash()


def test_runner_preflight_rejects_hash_mismatch(five_day_clock):
    ds = SignalDataset.of([_sig(SignalAction.ENTRY, date(2024, 1, 2))], strategy_run_id=SRUN)
    bad_ref = StrategyRunRef(
        strategy_run_id=SRUN,
        schema_version=SIGNAL_DATASET_SCHEMA_VERSION,
        content_hash="0" * 64,  # wrong
    )
    with pytest.raises(PreflightError):
        _runner(five_day_clock).run(
            ds, date(2024, 1, 2), date(2024, 1, 8), strategy_run_ref=bad_ref
        )


def test_runner_preflight_rejects_schema_mismatch(five_day_clock):
    ds = SignalDataset.of([_sig(SignalAction.ENTRY, date(2024, 1, 2))], strategy_run_id=SRUN)
    bad_ref = StrategyRunRef(
        strategy_run_id=SRUN, schema_version="p0.OLD", content_hash=ds.content_hash()
    )
    with pytest.raises(PreflightError):
        _runner(five_day_clock).run(
            ds, date(2024, 1, 2), date(2024, 1, 8), strategy_run_ref=bad_ref
        )


def test_runner_build_backtest_run(five_day_clock):
    ds = SignalDataset.of([_sig(SignalAction.ENTRY, date(2024, 1, 2))], strategy_run_id=SRUN)
    runner = _runner(five_day_clock)
    manifest = runner.run(ds, date(2024, 1, 2), date(2024, 1, 8))
    run = runner.build_backtest_run(manifest)
    assert run.backtest_run_id == BTRUN
    assert run.strategy_run_ref.strategy_run_id == SRUN
    assert run.initial_cash == Decimal("100000")


def test_signal_on_last_day_is_not_executed(five_day_clock):
    # No-lookahead / range guard: a signal decided on the final day has no
    # next trading day inside the range, so it must NOT fill.
    ds = SignalDataset.of([_sig(SignalAction.ENTRY, date(2024, 1, 8))], strategy_run_id=SRUN)
    manifest = _runner(five_day_clock).run(ds, date(2024, 1, 2), date(2024, 1, 8))
    assert manifest.signal_count == 1
    assert manifest.order_count == 0
    assert manifest.fill_count == 0
    assert manifest.final_cash == Decimal("100000")


def test_one_strategy_run_consumed_by_two_backtest_runs(five_day_clock):
    # matrix.md §4: a StrategyRun may be consumed by multiple BacktestRuns.
    ds = SignalDataset.of(
        [_sig(SignalAction.ENTRY, date(2024, 1, 2)), _sig(SignalAction.EXIT, date(2024, 1, 4))],
        strategy_run_id=SRUN,
    )
    m1 = FixtureBacktestRunner(
        five_day_clock, LISTING, Decimal("100000"), "bt-A"
    ).run(ds, date(2024, 1, 2), date(2024, 1, 8))
    m2 = FixtureBacktestRunner(
        five_day_clock, LISTING, Decimal("200000"), "bt-B"
    ).run(ds, date(2024, 1, 2), date(2024, 1, 8))
    assert m1.strategy_run_ref.strategy_run_id == m2.strategy_run_ref.strategy_run_id == SRUN
    assert m1.backtest_run_id != m2.backtest_run_id
    # same signals, different capital -> same trades (fixed 100 shares), same PnL
    assert m1.final_cash == Decimal("100200")
    assert m2.final_cash == Decimal("200200")
