"""P1 multi-listing PortfolioBacktestRunner tests + independent reference model."""

from __future__ import annotations

from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.kernel_execution import FixedSharesAllocation
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.tasks.run_portfolio_backtest import (
    AllocationSpecError,
    parse_allocation,
)
from tests.backtest.builders.validated_test_runners import FixturePortfolioBacktestRunner
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.portfolio.conftest import A_SERIES, DAYS, build_multi_clock

SRUN = "srun-multi"


@pytest.mark.parametrize(
    "spec",
    (
        "fixed-shares:100.5",
        "fixed-shares:NaN",
        "fixed-shares:Infinity",
        "fixed-shares:-Infinity",
    ),
)
def test_fixed_shares_allocation_rejects_non_integer_or_non_finite_count(spec):
    with pytest.raises(AllocationSpecError, match="finite whole number of shares"):
        parse_allocation(spec)


def test_fixed_shares_allocation_accepts_an_integer_lot_count():
    allocation = parse_allocation("fixed-shares:200")
    assert isinstance(allocation, FixedSharesAllocation)
    assert allocation.shares == 200
    assert allocation.params() == {"shares": 200, "lot": 100}


@pytest.mark.parametrize("shares", (100.0, Decimal("100"), Decimal("100.5"), True))
def test_fixed_shares_policy_rejects_non_integer_runtime_values(shares):
    with pytest.raises(ValueError, match="shares must be an integer"):
        FixedSharesAllocation(shares)


def _sig(lid, d, action):
    return Signal(SRUN, lid, d, action)


def _dataset():
    return SignalDataset.of(
        [
            _sig("A", DAYS[0], SignalAction.ENTRY),  # fills Jan3 open=10
            _sig("A", DAYS[2], SignalAction.EXIT),   # fills Jan5 open=12
            _sig("B", DAYS[1], SignalAction.ENTRY),  # fills Jan4 open=20
        ],
        SRUN,
    )


def test_multi_listing_end_to_end(two_listing_clock, universe_ab):
    m = FixturePortfolioBacktestRunner(
        two_listing_clock, universe_ab, Decimal("100000"), "bt-multi"
    ).run(_dataset(), DAYS[0], DAYS[6])
    assert m.order_count == 3 and m.fill_count == 3 and m.rejected_count == 0
    assert m.final_cash == Decimal("98200")
    assert m.final_equity == Decimal("100400")
    assert set(m.final_positions) == {"B"}
    assert m.final_positions["B"].quantity == 100
    # multi-security identity: universe, not a single listing
    assert m.listing_id is None
    assert m.universe_size == 2
    assert m.universe_tag == universe_ab.tag()


def test_reference_model_matches_multi(two_listing_clock, universe_ab):
    # Independent hand computation (does NOT use executor/ledger/runner):
    #   A: -100*10 (buy Jan3) +100*12 (sell Jan5); B: -100*20 (buy Jan4)
    cash = Decimal("100000") - Decimal("1000") + Decimal("1200") - Decimal("2000")
    equity = cash + Decimal("100") * Decimal("22")  # B marked at Jan10 close=22
    assert cash == Decimal("98200") and equity == Decimal("100400")
    m = FixturePortfolioBacktestRunner(
        two_listing_clock, universe_ab, Decimal("100000"), "bt-ref"
    ).run(_dataset(), DAYS[0], DAYS[6])
    assert m.final_cash == cash
    assert m.final_equity == equity


def test_cross_listing_position_isolation(two_listing_clock, universe_ab):
    m = FixturePortfolioBacktestRunner(
        two_listing_clock, universe_ab, Decimal("100000"), "bt-iso"
    ).run(_dataset(), DAYS[0], DAYS[6])
    # A round-tripped to flat; only B remains. No cross-listing bleed.
    assert "A" not in m.final_positions
    assert m.final_positions["B"].quantity == 100
    assert m.final_positions["B"].average_cost == Decimal("20")


def test_no_exec_bar_is_rejected_not_fabricated():
    # C has a bar on Jan2 but is halted Jan3 -> its ENTRY cannot fill, must reject.
    clock = build_multi_clock({"A": A_SERIES, "C": {DAYS[0]: (10, 10)}}, calendar=DAYS)
    ds = SignalDataset.of([_sig("C", DAYS[0], SignalAction.ENTRY)], SRUN)
    m = FixturePortfolioBacktestRunner(
        clock, Universe.of(["A", "C"]), Decimal("100000"), "bt-halt"
    ).run(ds, DAYS[0], DAYS[6])
    assert m.order_count == 0 and m.fill_count == 0 and m.rejected_count == 1
    assert m.final_cash == Decimal("100000")  # untouched


def test_listing_outside_universe_is_rejected(two_listing_clock):
    ds = SignalDataset.of([_sig("B", DAYS[1], SignalAction.ENTRY)], SRUN)
    m = FixturePortfolioBacktestRunner(
        two_listing_clock,
        Universe.of(["A"]),
        Decimal("100000"),
        "bt-uni",
    ).run(ds, DAYS[0], DAYS[6])
    assert m.order_count == 0 and m.rejected_count == 1
    assert m.final_cash == Decimal("100000")
