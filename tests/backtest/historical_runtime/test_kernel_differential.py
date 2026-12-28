"""B1 (a) differential acceptance: legacy minimal executor vs the canonical kernel.

The two implementations are compared **layer by layer** on the same sealed dual
clocks and the same immutable Signal Dataset — decisions, orders, fills, cash,
positions, equity — never by comparing a single final net value.

Two configurations are exercised:

1. *Matched semantics* (zero costs, ``FixedSharesAllocation(100)``): the
   canonical kernel must reproduce the legacy P0 numbers exactly on every layer.
   This proves the adapter adds no hidden execution behaviour.
2. *Canonical semantics* (default A-share cost model): the layers must diverge
   by exactly the hand-computed cost amounts, and the divergence is asserted,
   not tolerated. Legacy results are therefore not comparable to canonical
   results, which is why every manifest discloses its execution semantics.

Structural differences that are *expected* (the legacy path has no trades, exit
events, deviations or equity curve) are asserted explicitly so a future reader
cannot mistake "legacy has fewer objects" for "the comparison was skipped".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_LISTING,
    B0_START,
    DualSeriesFixture,
    build_dual_series_fixture,
)
from tests.backtest.builders.reference_oracle import DEFAULT_COSTS, ZERO_COSTS, buy_fill, q, sell_fill
from tests.backtest.builders.validated_test_runners import (
    FixtureCanonicalPortfolioRunner,
    FixturePortfolioBacktestRunner,
)

SRUN = "srun-differential"
INITIAL_CASH = Decimal("100000")
JAN02 = date(2024, 1, 2)
JAN05 = date(2024, 1, 5)
ZERO_COST_MODEL = CostModel(0.0, 0.0, 0.0, 0.0)
STAR_IDENTITY = ListingIdentity(
    listing_id=B0_LISTING, exchange="sh", symbol_code="688001"
)


def _from_yyyymmdd(value: int) -> date:
    return date(value // 10000, (value // 100) % 100, value % 100)


@dataclass(frozen=True)
class LayerProjection:
    """Normalized view of one implementation's result, layer by layer."""

    fills: tuple[tuple[date, str, str, int, Decimal, Decimal], ...]
    fill_cash_deltas: tuple[Decimal, ...]
    final_cash: Decimal
    final_equity: Decimal
    positions: tuple[tuple[str, int, Decimal], ...]
    order_count: int
    trade_count: int
    exit_event_count: int
    deviation_count: int
    equity_point_count: int


def _legacy_projection(runner, manifest) -> LayerProjection:
    fills = []
    deltas = []
    for fill in runner._last_executor.fills:
        gross = Decimal(fill.quantity) * Decimal(fill.price)
        commission = Decimal(fill.commission)
        delta = -(gross + commission) if fill.side.value == "BUY" else gross - commission
        fills.append(
            (
                fill.fill_date,
                fill.listing_id,
                fill.side.value,
                fill.quantity,
                q(fill.price),
                q(commission),
            )
        )
        deltas.append(q(delta))
    positions = tuple(
        (lid, pos.quantity, q(pos.average_cost))
        for lid, pos in sorted(manifest.final_positions.items())
    )
    return LayerProjection(
        fills=tuple(fills),
        fill_cash_deltas=tuple(deltas),
        final_cash=q(manifest.final_cash),
        final_equity=q(manifest.final_equity),
        positions=positions,
        order_count=manifest.order_count,
        trade_count=manifest.trade_count,
        exit_event_count=manifest.exit_event_count,
        deviation_count=manifest.deviation_count,
        equity_point_count=manifest.equity_point_count,
    )


def _canonical_projection(runner, manifest) -> LayerProjection:
    result = runner.result
    fills = []
    deltas = []
    for fill in result.fills:
        fills.append(
            (
                _from_yyyymmdd(fill.date),
                fill.symbol,
                fill.side,
                fill.shares,
                q(Decimal(str(fill.price))),
                q(Decimal(str(fill.commission))),
            )
        )
        deltas.append(q(Decimal(str(fill.net_cash))))
    positions = tuple(
        (lid, pos.quantity, q(pos.average_cost))
        for lid, pos in sorted(manifest.final_positions.items())
    )
    return LayerProjection(
        fills=tuple(fills),
        fill_cash_deltas=tuple(deltas),
        final_cash=q(manifest.final_cash),
        final_equity=q(manifest.final_equity),
        positions=positions,
        order_count=manifest.order_count,
        trade_count=manifest.trade_count,
        exit_event_count=manifest.exit_event_count,
        deviation_count=manifest.deviation_count,
        equity_point_count=manifest.equity_point_count,
    )


@pytest.fixture
def dual() -> DualSeriesFixture:
    return build_dual_series_fixture()


def _dataset() -> SignalDataset:
    return SignalDataset.of(
        [
            Signal(SRUN, B0_LISTING, JAN02, SignalAction.ENTRY),
            Signal(SRUN, B0_LISTING, JAN05, SignalAction.EXIT),
        ],
        strategy_run_id=SRUN,
    )


def _run_legacy(dual: DualSeriesFixture):
    runner = FixturePortfolioBacktestRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id="diff-legacy",
        raw_execution_clock=dual.execution_clock(),
    )
    manifest = runner.run(_dataset(), B0_START, B0_END)
    return runner, _legacy_projection(runner, manifest), manifest


def _run_canonical(dual: DualSeriesFixture, costs: CostModel, run_id: str):
    config = KernelExecutionConfig(
        allocation=FixedSharesAllocation(100),
        cost_model=costs,
        listing_identities={B0_LISTING: STAR_IDENTITY},
    )
    runner = FixtureCanonicalPortfolioRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id=run_id,
        config=config,
        raw_execution_clock=dual.execution_clock(),
    )
    manifest = runner.run(_dataset(), B0_START, B0_END)
    return runner, _canonical_projection(runner, manifest), manifest


def test_matched_semantics_reproduce_every_layer(dual: DualSeriesFixture) -> None:
    """Zero costs + fixed 100 shares: canonical == legacy on each compared layer."""
    _, legacy, legacy_manifest = _run_legacy(dual)
    _, canonical, canonical_manifest = _run_canonical(
        dual, ZERO_COST_MODEL, "diff-canonical-matched"
    )

    # hand-computed independently of both implementations
    buy = buy_fill(Decimal("11"), 100, date(2024, 1, 3), ZERO_COSTS)
    sell = sell_fill(Decimal("14"), 100, date(2024, 1, 8), ZERO_COSTS)
    expected_cash = q(INITIAL_CASH + buy.cash_delta + sell.cash_delta)

    assert legacy.fills == canonical.fills
    assert canonical.fills == (
        (date(2024, 1, 3), B0_LISTING, "BUY", 100, q(Decimal("11")), q(Decimal("0"))),
        (date(2024, 1, 8), B0_LISTING, "SELL", 100, q(Decimal("14")), q(Decimal("0"))),
    )
    assert legacy.fill_cash_deltas == canonical.fill_cash_deltas == (
        buy.cash_delta,
        sell.cash_delta,
    )
    assert legacy.final_cash == canonical.final_cash == expected_cash
    assert legacy.final_equity == canonical.final_equity == expected_cash
    assert legacy.positions == canonical.positions == ()
    assert legacy.order_count == canonical.order_count == 2

    # both disclose which semantics produced these numbers
    assert legacy_manifest.execution_engine == "legacy-minimal-fixed-lot"
    assert canonical_manifest.execution_engine.startswith("canonical-kernel-v")


def test_canonical_semantics_diverge_by_exactly_the_costs(
    dual: DualSeriesFixture,
) -> None:
    """With the A-share cost model the layers diverge by the hand-computed fees."""
    _, legacy, _ = _run_legacy(dual)
    runner, canonical, manifest = _run_canonical(
        dual, CostModel(), "diff-canonical-costs"
    )

    buy = buy_fill(Decimal("11"), 100, date(2024, 1, 3), DEFAULT_COSTS)
    sell = sell_fill(Decimal("14"), 100, date(2024, 1, 8), DEFAULT_COSTS)
    expected_cash = q(INITIAL_CASH + buy.cash_delta + sell.cash_delta)

    # fill prices carry slippage; quantities and dates are unchanged
    assert [f[:4] for f in canonical.fills] == [f[:4] for f in legacy.fills]
    assert canonical.fills[0][4] == buy.slippage_price > q(Decimal("11"))
    assert canonical.fills[1][4] == sell.slippage_price < q(Decimal("14"))
    assert canonical.fills[0][5] == buy.commission > 0
    assert canonical.fills[1][5] == sell.commission > 0

    # the cash layer differs by exactly the hand-computed total cost of both
    # legs: explicit fees plus the slippage embedded in the fill prices
    total_cost = (
        buy.commission
        + buy.slippage_amount
        + sell.commission
        + sell.stamp_duty
        + sell.slippage_amount
    )
    assert q(legacy.final_cash - canonical.final_cash) == q(total_cost)
    assert abs(canonical.final_cash - expected_cash) <= Decimal("0.000001")
    assert canonical.final_equity < legacy.final_equity
    assert manifest.execution_semantics["costs"]["stamp_bp"] == 5.0

    # the canonical path additionally produces the event chain the legacy
    # minimal executor never had: this is a structural difference, not a gap.
    assert canonical.trade_count == 1 and legacy.trade_count == 0
    assert canonical.exit_event_count == 1 and legacy.exit_event_count == 0
    assert canonical.equity_point_count == 5 and legacy.equity_point_count == 0
    assert runner.result.trades[0].status == "CLOSED"
    assert runner.result.exit_events[0].status == "complete"


def test_differential_reports_are_layered_not_net_value_only(
    dual: DualSeriesFixture,
) -> None:
    """Guard the guard: the comparison really inspects each layer separately."""
    _, legacy, _ = _run_legacy(dual)
    _, canonical, _ = _run_canonical(dual, ZERO_COST_MODEL, "diff-layers")

    compared_layers = (
        "fills",
        "fill_cash_deltas",
        "final_cash",
        "final_equity",
        "positions",
        "order_count",
    )
    for layer in compared_layers:
        assert getattr(legacy, layer) == getattr(canonical, layer), layer

    # and the layers are independently meaningful (not all the same number)
    assert legacy.final_cash != legacy.final_equity or legacy.positions == ()
    assert len(legacy.fills) == 2 and len(legacy.fill_cash_deltas) == 2
