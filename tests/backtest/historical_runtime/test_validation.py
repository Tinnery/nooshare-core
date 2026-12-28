"""Independent accounting validation: positive proofs and attack cases.

A validator that only ever passes is worthless, so every check is attacked with
a tampered fact and must report FAIL with a specific message. The results under
test come from the canonical kernel through the Host adapter, on the sealed
Raw/HFQ fixture — the validator itself never calls the engine or the ledger.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.models import (
    BacktestResult,
    TargetDeviation,
    TradeFillAllocation,
)
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.historical_runtime.validation import (
    CHECK_ALLOCATION_WITHIN_FILL,
    CHECK_CASH_RECONCILIATION,
    CHECK_EQUITY_IDENTITY,
    CHECK_FILL_REFERENCES_ORDER,
    CHECK_ORDER_STATUS_CONSISTENCY,
    CHECK_POSITION_CONSISTENCY,
    CHECK_TRADE_TRACEABILITY,
    CHECK_UNEXECUTED_HAS_REASON,
    FAIL,
    PASS,
    validate_result,
)
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_START,
    build_dual_series_fixture,
)
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

SRUN = "srun-validation"
INITIAL_CASH = Decimal("100000")
JAN02 = date(2024, 1, 2)
JAN05 = date(2024, 1, 5)
ZERO_COSTS = CostModel(0.0, 0.0, 0.0, 0.0)
LISTING_UUID = "11111111-1111-1111-1111-111111111111"


def _run_canonical(listing_id: str = LISTING_UUID, *, with_exit: bool = True):
    dual = build_dual_series_fixture()
    # the B0 fixture listing id is not a UUID; the canonical fact path keys by
    # listing UUID, so this test uses a UUID-shaped alias over the same prices.
    raw_bars = tuple(replace(b, listing_id=listing_id) for b in dual.raw_bars)
    hfq_bars = tuple(replace(b, listing_id=listing_id) for b in dual.hfq_bars)
    research = dual.clock_for(hfq_bars, "market.daily_bar_hfq")
    execution = dual.clock_for(raw_bars, "market.daily_bar")
    runner = FixtureCanonicalPortfolioRunner(
        clock=research,
        universe=Universe.of([listing_id]),
        initial_cash=INITIAL_CASH,
        backtest_run_id="validation-run",
        config=KernelExecutionConfig(
            allocation=FixedSharesAllocation(100),
            cost_model=ZERO_COSTS,
            listing_identities={
                listing_id: ListingIdentity(listing_id, exchange="sh", symbol_code="688001")
            },
        ),
        raw_execution_clock=execution,
    )
    signals = [Signal(SRUN, listing_id, JAN02, SignalAction.ENTRY)]
    if with_exit:
        signals.append(Signal(SRUN, listing_id, JAN05, SignalAction.EXIT))
    dataset = SignalDataset.of(signals, strategy_run_id=SRUN)
    manifest = runner.run(dataset, B0_START, B0_END)
    return runner, manifest


@pytest.fixture(scope="module")
def canonical_run():
    runner, manifest = _run_canonical()
    assert runner.result is not None
    assert manifest.fill_count == 2  # entry Jan03 + exit Jan08
    return runner.result, manifest


@pytest.fixture(scope="module")
def open_position_run():
    """Entry-only run: the position is still open at the end of the window."""
    runner, manifest = _run_canonical(with_exit=False)
    assert runner.result is not None
    assert manifest.fill_count == 1
    assert manifest.final_positions, "expected an open position at the final day"
    return runner.result, manifest


def _validate(result: BacktestResult, manifest) -> dict[str, str]:
    outcomes = validate_result(
        result,
        initial_cash=manifest.initial_cash,
        final_cash=manifest.final_cash,
        final_equity=manifest.final_equity,
    )
    return {o.check_id: o for o in outcomes}


def test_all_checks_pass_on_an_untampered_run(canonical_run) -> None:
    result, manifest = canonical_run
    outcomes = _validate(result, manifest)
    failing = {k: v.message for k, v in outcomes.items() if v.status != PASS}
    assert failing == {}
    assert len(outcomes) == 9


def test_tampered_fill_breaks_cash_reconciliation(canonical_run) -> None:
    result, manifest = canonical_run
    tampered = replace(result.fills[0], price=result.fills[0].price + 1)
    attacked = BacktestResult(
        metadata=result.metadata,
        equity_curve=result.equity_curve,
        positions=result.positions,
        orders=result.orders,
        fills=[tampered, *result.fills[1:]],
        trades=result.trades,
        trade_fill_allocations=result.trade_fill_allocations,
        ledger=result.ledger,
        costs=result.costs,
        metrics=result.metrics,
        deviations=result.deviations,
        exit_events=result.exit_events,
    )
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_CASH_RECONCILIATION].status == FAIL
    assert "final_cash" in outcomes[CHECK_CASH_RECONCILIATION].message


def test_orphan_fill_is_detected(canonical_run) -> None:
    result, manifest = canonical_run
    orphan = replace(result.fills[0], order_id="no-such-order")
    attacked = replace(result, fills=[orphan, *result.fills[1:]])
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_FILL_REFERENCES_ORDER].status == FAIL
    assert "unknown order" in outcomes[CHECK_FILL_REFERENCES_ORDER].message


def test_overfilled_order_is_detected(canonical_run) -> None:
    result, manifest = canonical_run
    # request 1 share, keep a 100-share fill -> cumulative overfill
    shrunk = replace(result.orders[0], requested_shares=1, filled_shares=1)
    attacked = replace(result, orders=[shrunk, *result.orders[1:]])
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_FILL_REFERENCES_ORDER].status == FAIL


def test_inconsistent_order_status_is_detected(canonical_run) -> None:
    result, manifest = canonical_run
    bogus = replace(result.orders[0], status="FILLED", filled_shares=0)
    attacked = replace(result, orders=[bogus, *result.orders[1:]])
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_ORDER_STATUS_CONSISTENCY].status == FAIL


def test_silent_deviation_is_detected(canonical_run) -> None:
    result, manifest = canonical_run
    silent = TargetDeviation(
        date=20240108, symbol=LISTING_UUID, target_weight=0.0,
        target_shares=100, filled_shares=0, reason="",
    )
    attacked = replace(result, deviations=[*result.deviations, silent])
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_UNEXECUTED_HAS_REASON].status == FAIL


def test_fake_closed_trade_is_detected(canonical_run) -> None:
    result, manifest = canonical_run
    assert result.trades, "fixture must produce a trade to attack"
    faked = replace(result.trades[0], status="CLOSED", open_qty=100, closed_date=None)
    attacked = replace(result, trades=[faked])
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_TRADE_TRACEABILITY].status == FAIL
    assert "open_qty" in outcomes[CHECK_TRADE_TRACEABILITY].message


def test_over_allocation_is_detected(canonical_run) -> None:
    result, manifest = canonical_run
    fill = result.fills[0]
    excess = TradeFillAllocation(
        trade_id=fill.trade_id or result.trades[0].trade_id,
        fill_id=fill.fill_id,
        allocation_role="ENTRY",
        allocated_qty=fill.shares + 1,
    )
    attacked = replace(
        result, trade_fill_allocations=[*result.trade_fill_allocations, excess]
    )
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_ALLOCATION_WITHIN_FILL].status == FAIL


def test_broken_equity_identity_is_detected(open_position_run) -> None:
    """Inflating a held position's market value must break cash + MV = equity."""
    result, manifest = open_position_run
    last_date = result.equity_curve[-1].date
    held = [s for s in result.positions if s.date == last_date]
    assert held, "the open-position run must hold shares on the final day"
    inflated = [
        replace(s, market_value=s.market_value + 500) if s.date == last_date else s
        for s in result.positions
    ]
    attacked = replace(result, positions=inflated)
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_EQUITY_IDENTITY].status == FAIL
    assert "total_asset" in outcomes[CHECK_EQUITY_IDENTITY].message


def test_position_snapshot_mismatch_is_detected(canonical_run) -> None:
    """Final holdings must equal buys minus sells derived from fills alone."""
    result, manifest = canonical_run
    entry_fill = next(f for f in result.fills if f.side == "BUY")
    phantom = replace(entry_fill, shares=entry_fill.shares + 100)
    attacked = replace(
        result,
        fills=[phantom, *result.fills[1:]],
        # positions snapshots left untouched -> derived != recorded
    )
    outcomes = _validate(attacked, manifest)
    assert outcomes[CHECK_POSITION_CONSISTENCY].status == FAIL
