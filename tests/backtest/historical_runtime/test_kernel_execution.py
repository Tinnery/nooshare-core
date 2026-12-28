"""B1 convergence acceptance: the Signal Dataset path runs on the canonical kernel.

Every numeric expectation is hand-computed with the zero-import Decimal oracle
(``tests/builders/reference_oracle.py``) — never by calling the production
accounting, cost or execution modules. The oracle is the independent reference
model required by B1 (a); these tests are the layer-by-layer acceptance for the
adapter that connects ``historical_runtime`` to ``execution.engine``.

Fixture semantics (tests/builders/b0_market_inputs.py):
  official days  Jan02 Jan03 Jan04(halt) Jan05 Jan08
  Raw            o10    o11   --          o13   o14   (close = 10/11/-/13/14)
  HFQ            2x Raw, so any price-convention mix is detectable
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.corporate_actions import CASH_DIVIDEND, CorporateActionEvent
from nooshare_core.backtest.domain.models import EXIT_STOP_LOSS
from nooshare_core.backtest.domain.rules import R_GAP_UP_TOO_HIGH, RuleSet
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    EXECUTION_ENGINE,
    EqualWeightAllocation,
    FixedCashAllocation,
    FixedFractionAllocation,
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
    build_kernel_bars,
)
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ, SOURCE_RAW
from nooshare_core.backtest.historical_runtime.models import Bar, Signal, SignalAction
from nooshare_core.backtest.historical_runtime.runner import PreflightError
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION_V2,
    Selection,
    SignalDataset,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_LISTING,
    B0_START,
    DualSeriesFixture,
    build_dual_series_fixture,
)
from tests.backtest.builders.reference_oracle import (
    DEFAULT_COSTS,
    ZERO_COSTS,
    PositionExpectation,
    apply_buy,
    buy_fill,
    mark_to_market,
    q,
    sell_fill,
)
from tests.backtest.builders.trusted_clock_factory import seal_test_clock
from tests.backtest.builders.validated_test_runners import (
    FixtureCanonicalPortfolioRunner,
    FixturePortfolioBacktestRunner,
)

SRUN = "srun-canonical"
INITIAL_CASH = Decimal("100000")
JAN02, JAN03, JAN04, JAN05, JAN08 = (
    date(2024, 1, 2),
    date(2024, 1, 3),
    date(2024, 1, 4),
    date(2024, 1, 5),
    date(2024, 1, 8),
)
ZERO_COST_MODEL = CostModel(0.0, 0.0, 0.0, 0.0)
# Explicit exchange identity: the limit resolver classifies 68xxxx as STAR board
# (20%), so the Jan03 open at exactly +10% of the Jan02 close is tradable.
STAR_IDENTITY = ListingIdentity(
    listing_id=B0_LISTING, exchange="sh", symbol_code="688001"
)


@pytest.fixture
def dual() -> DualSeriesFixture:
    return build_dual_series_fixture()


def _dataset(*signals: Signal) -> SignalDataset:
    return SignalDataset.of(list(signals), strategy_run_id=SRUN)


def _selection_dataset(
    decision_days: tuple[date, ...],
    selections: tuple[Selection, ...],
    signals: tuple[Signal, ...] = (),
) -> SignalDataset:
    return SignalDataset.of(
        list(signals),
        strategy_run_id=SRUN,
        schema_version=SIGNAL_DATASET_SCHEMA_VERSION_V2,
        selections=selections,
        decision_days=decision_days,
    )


def _signal(day: date, action: SignalAction, listing_id: str = B0_LISTING) -> Signal:
    return Signal(SRUN, listing_id, day, action)


def _config(
    *,
    allocation=None,
    costs: CostModel | None = None,
    rules: RuleSet | None = None,
    identities: dict[str, ListingIdentity] | None = None,
) -> KernelExecutionConfig:
    return KernelExecutionConfig(
        allocation=allocation if allocation is not None else FixedSharesAllocation(100),
        cost_model=ZERO_COST_MODEL if costs is None else costs,
        rules=RuleSet() if rules is None else rules,
        listing_identities=(
            {B0_LISTING: STAR_IDENTITY} if identities is None else identities
        ),
    )


def _canonical(dual: DualSeriesFixture, config: KernelExecutionConfig, run_id: str):
    return FixtureCanonicalPortfolioRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id=run_id,
        config=config,
        raw_execution_clock=dual.execution_clock(),
    )


# --- 1. entry executes on the canonical kernel at the Raw open --------------


def test_entry_fills_at_raw_open_with_oracle_accounting(dual: DualSeriesFixture) -> None:
    runner = _canonical(dual, _config(), "canon-entry")
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)

    assert manifest.execution_engine == EXECUTION_ENGINE
    assert manifest.fill_count == 1
    fill = runner.result.fills[0]
    assert fill.date == 20240103  # next official day, not the decision day
    assert fill.shares == 100

    expected = buy_fill(Decimal("11"), 100, JAN03, ZERO_COSTS)
    assert Decimal(str(fill.price)) == expected.slippage_price  # Raw open, no slippage
    assert Decimal(str(fill.price)) != Decimal("22")  # never the HFQ open

    position = apply_buy(PositionExpectation(0, Decimal("0")), expected)
    mark = mark_to_market(
        INITIAL_CASH + expected.cash_delta, ((100, Decimal("14")),), INITIAL_CASH
    )
    assert manifest.final_cash == mark.cash == q(Decimal("98900"))
    assert manifest.final_equity == mark.equity == q(Decimal("100300"))
    held = manifest.final_positions[B0_LISTING]
    assert held.quantity == position.shares
    assert held.average_cost == position.average_cost == q(Decimal("11"))


def test_costs_are_charged_and_disclosed(dual: DualSeriesFixture) -> None:
    runner = _canonical(dual, _config(costs=CostModel()), "canon-costs")
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)

    expected = buy_fill(Decimal("11"), 100, JAN03, DEFAULT_COSTS)
    expected_cash = q(INITIAL_CASH + expected.cash_delta)
    # The canonical kernel still computes money in float and rounds at 6 dp;
    # the oracle is Decimal HALF_UP. Agreement within one quantum is the
    # acceptance bound until the Decimal migration reaches the kernel.
    assert abs(manifest.final_cash - expected_cash) <= Decimal("0.000001")
    assert manifest.final_cash < q(Decimal("98900"))  # fees really were charged

    fill = runner.result.fills[0]
    assert Decimal(str(fill.commission)) > 0
    assert abs(Decimal(str(fill.commission)) - expected.commission) <= Decimal("0.000001")
    assert manifest.execution_semantics["costs"]["commission_bp"] == 2.5


# --- 2. exit closes the position through the canonical exit lifecycle -------


def test_exit_closes_position_and_records_exit_event(dual: DualSeriesFixture) -> None:
    runner = _canonical(dual, _config(), "canon-exit")
    manifest = runner.run(
        _dataset(
            _signal(JAN02, SignalAction.ENTRY), _signal(JAN05, SignalAction.EXIT)
        ),
        B0_START,
        B0_END,
    )

    buy = buy_fill(Decimal("11"), 100, JAN03, ZERO_COSTS)
    sell = sell_fill(Decimal("14"), 100, JAN08, ZERO_COSTS)
    expected_cash = q(INITIAL_CASH + buy.cash_delta + sell.cash_delta)

    assert manifest.fill_count == 2
    assert manifest.final_positions == {}
    assert manifest.final_cash == expected_cash == q(Decimal("100300"))
    assert manifest.final_equity == expected_cash  # flat: equity == cash

    assert manifest.trade_count == 1
    trade = runner.result.trades[0]
    assert trade.status == "CLOSED"
    assert Decimal(str(trade.net_pnl)) == q(Decimal("300"))  # (14 - 11) * 100

    assert manifest.exit_event_count == 1
    assert runner.result.exit_events[0].status == "complete"
    assert runner.result.exit_events[0].reason == "STRATEGY_EXIT"


# --- 3. A-share rules are enforced, not bypassed ---------------------------


def test_halted_execution_day_is_rejected_not_skipped(dual: DualSeriesFixture) -> None:
    """Jan04 is an official day with no Raw bar: report, never jump to Jan05."""
    runner = _canonical(dual, _config(), "canon-halt")
    manifest = runner.run(_dataset(_signal(JAN03, SignalAction.ENTRY)), B0_START, B0_END)

    assert manifest.fill_count == 0
    assert manifest.final_cash == q(INITIAL_CASH)
    assert manifest.final_positions == {}
    assert (B0_LISTING, "NO_MARKET_DATA") in runner.rejected_signals
    assert manifest.rejected_count == 1


def _custom_clocks(
    prices: dict[date, tuple[str, str, int]]
) -> tuple[DailyClock, DailyClock, list[date]]:
    """Sealed dual clocks from ``{day: (open, close, volume)}``; HFQ = 2x Raw."""
    days = sorted(prices)
    calendar = TradingCalendar(list(days))

    def _bars(factor: Decimal) -> list[Bar]:
        return [
            Bar(
                listing_id=B0_LISTING,
                trade_date=day,
                open=Decimal(prices[day][0]) * factor,
                high=Decimal(prices[day][0]) * factor,
                low=Decimal(prices[day][0]) * factor,
                close=Decimal(prices[day][1]) * factor,
                volume=prices[day][2],
            )
            for day in days
        ]

    def _clock(bars: list[Bar], source_product: str) -> DailyClock:
        clock = DailyClock(
            calendar=calendar,
            bar_store=DailyBarStore(bars),
            source_product=source_product,
            calendar_source="official",
        )
        return seal_test_clock(
            clock, source_product=source_product, calendar_source="official"
        )

    return (
        _clock(_bars(Decimal("2")), SOURCE_HFQ),
        _clock(_bars(Decimal("1")), SOURCE_RAW),
        days,
    )


def _custom_runner(
    research: DailyClock, execution: DailyClock, run_id: str, config=None
) -> FixtureCanonicalPortfolioRunner:
    return FixtureCanonicalPortfolioRunner(
        clock=research,
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id=run_id,
        config=config if config is not None else _config(),
        raw_execution_clock=execution,
    )


def test_limit_down_exit_is_rejected_and_retried() -> None:
    """An exit cannot be forced through a limit-down open; it is rejected and left pending.

    STAR board (identity 68xxxx) limit-down on Jan04 = 11 * (1 - 0.20) = 8.80,
    and the Jan04 Raw open is exactly 8.80.
    """
    research, execution, _ = _custom_clocks(
        {
            JAN02: ("10", "10", 1000),
            JAN03: ("11", "11", 1000),
            JAN04: ("8.8", "9", 1000),
        }
    )
    runner = _custom_runner(research, execution, "canon-limit-down")
    manifest = runner.run(
        _dataset(
            _signal(JAN02, SignalAction.ENTRY), _signal(JAN03, SignalAction.EXIT)
        ),
        JAN02,
        JAN04,
    )

    assert manifest.fill_count == 1  # only the entry filled
    reasons = [reason for _, reason in runner.rejected_signals]
    assert "OPEN_LIMIT_DOWN" in reasons
    assert "PENDING_EXIT_STRATEGY_EXIT_INCOMPLETE" in reasons
    # the position is retained, never silently closed at an impossible price
    assert manifest.final_positions[B0_LISTING].quantity == 100
    assert manifest.final_cash == q(Decimal("98900"))
    assert manifest.final_equity == q(Decimal("98900") + Decimal("900"))


def test_zero_volume_execution_day_is_rejected() -> None:
    """A bar with zero volume is a non-tradable day, not an unknown one."""
    research, execution, _ = _custom_clocks(
        {JAN02: ("10", "10", 1000), JAN03: ("11", "11", 0)}
    )
    runner = _custom_runner(research, execution, "canon-zero-volume")
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), JAN02, JAN03)

    assert manifest.fill_count == 0
    assert (B0_LISTING, "ZERO_VOLUME") in runner.rejected_signals
    assert manifest.final_cash == q(INITIAL_CASH)
    assert manifest.final_positions == {}


def test_t_plus_1_gate_is_enabled_and_disclosed(dual: DualSeriesFixture) -> None:
    """T+1 stays on for the canonical run; on the daily path it cannot bind.

    Decisions execute on the next official day and the kernel settles sells
    before buys, so a lot bought on day X is always eligible by day X+1. The
    gate itself is enforced by ``RuleSet`` and covered by the kernel tests
    (tests/unit/test_execution.py, test_ashare_cases.py, test_intraday.py).
    """
    runner = _canonical(dual, _config(), "canon-t1")
    manifest = runner.run(
        _dataset(
            _signal(JAN02, SignalAction.ENTRY), _signal(JAN05, SignalAction.EXIT)
        ),
        B0_START,
        B0_END,
    )

    assert manifest.execution_semantics["rules"]["enable_t_plus_1"] is True
    assert manifest.fill_count == 2
    assert not [r for _, r in runner.rejected_signals if r == "T_PLUS_1"]


def test_unresolved_identity_uses_conservative_limit_rejection(
    dual: DualSeriesFixture,
) -> None:
    """No exchange identity -> default main-board 10% limit -> Jan03 open is at the limit.

    The kernel refuses to trade rather than assume a wider board limit.
    """
    runner = _canonical(dual, _config(identities={}), "canon-nolimit-id")
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)

    assert manifest.fill_count == 0
    assert (B0_LISTING, "OPEN_LIMIT_UP") in runner.rejected_signals
    assert manifest.final_cash == q(INITIAL_CASH)
    assert (
        manifest.execution_semantics["listing_identity_source"]
        == "unresolved_main_board_default"
    )


def test_exit_without_position_does_not_block_later_entries(
    dual: DualSeriesFixture,
) -> None:
    """Regression: a zero-position EXIT must not poison the listing.

    The kernel used to create a zero-share ExitIntent that never completed and
    permanently excluded the listing from regular order derivation, so a dataset
    starting with an EXIT (a real shape: SMA death-cross before any golden
    cross) produced zero orders for the whole run. The exit is now recorded as
    ``exit_without_position`` and later entries execute normally.
    """
    runner = _canonical(dual, _config(), "canon-orphan-exit")
    manifest = runner.run(
        _dataset(
            _signal(JAN02, SignalAction.EXIT),   # nothing held yet
            _signal(JAN05, SignalAction.ENTRY),  # must still execute on Jan08
        ),
        B0_START,
        B0_END,
    )

    assert (B0_LISTING, "exit_without_position") in runner.rejected_signals
    assert manifest.fill_count == 1
    fill = runner.result.fills[0]
    assert fill.side == "BUY" and fill.date == 20240108
    assert Decimal(str(fill.price)) == Decimal("14")  # Raw open on Jan08
    assert manifest.final_positions[B0_LISTING].quantity == 100


def test_signal_outside_universe_is_rejected(dual: DualSeriesFixture) -> None:
    dataset = _dataset(
        _signal(JAN02, SignalAction.ENTRY),
        _signal(JAN02, SignalAction.ENTRY, listing_id="other-listing"),
    )
    runner = _canonical(dual, _config(), "canon-universe")
    manifest = runner.run(dataset, B0_START, B0_END)

    assert ("other-listing", "listing_not_in_universe") in runner.rejected_signals
    assert manifest.fill_count == 1  # only the in-universe listing traded
    assert all(fill.symbol == B0_LISTING for fill in runner.result.fills)


# --- 4. allocation is explicit, never a hidden default ---------------------


def test_allocation_policies_are_validated() -> None:
    with pytest.raises(ValueError):
        FixedSharesAllocation(150, lot=100)  # not a lot multiple
    with pytest.raises(ValueError):
        FixedSharesAllocation(0)
    with pytest.raises(ValueError):
        FixedFractionAllocation(Decimal("0"))
    with pytest.raises(ValueError):
        FixedFractionAllocation(Decimal("1.5"))
    with pytest.raises(ValueError):
        FixedCashAllocation(Decimal("-1"))


def test_fraction_allocation_sizes_from_decision_time_equity(
    dual: DualSeriesFixture,
) -> None:
    """50% of decision-close equity (100000) at the Jan03 Raw open 11 -> 4500 shares."""
    runner = _canonical(
        dual,
        _config(allocation=FixedFractionAllocation(Decimal("0.5"))),
        "canon-fraction",
    )
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)

    expected = buy_fill(Decimal("11"), 4500, JAN03, ZERO_COSTS)
    mark = mark_to_market(
        INITIAL_CASH + expected.cash_delta, ((4500, Decimal("14")),), INITIAL_CASH
    )
    assert runner.result.fills[0].shares == 4500
    assert manifest.final_cash == mark.cash
    assert manifest.final_equity == mark.equity
    assert manifest.execution_semantics["allocation_policy"] == "fixed_fraction"
    assert manifest.execution_semantics["allocation_params"] == {"fraction": "0.5"}


def test_cash_allocation_targets_absolute_amount(dual: DualSeriesFixture) -> None:
    """1100 of cash at the Raw open 11 -> exactly 100 shares (lot-rounded)."""
    runner = _canonical(
        dual, _config(allocation=FixedCashAllocation(Decimal("1100"))), "canon-cash"
    )
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)

    assert runner.result.fills[0].shares == 100
    assert manifest.final_cash == q(Decimal("98900"))


def test_selection_snapshot_drives_an_equal_weight_target(
    dual: DualSeriesFixture,
) -> None:
    """The snapshot, not signal rows, owns the target; an empty day liquidates."""
    dataset = _selection_dataset(
        (JAN02, JAN03, JAN04, JAN05),
        (
            Selection(JAN02, B0_LISTING, 1, 3.0),
            Selection(JAN03, B0_LISTING, 1, 3.0),
        ),
    )
    runner = _canonical(
        dual, _config(allocation=EqualWeightAllocation()), "canon-selection"
    )
    manifest = runner.run(dataset, B0_START, B0_END)

    # 100% target at the Jan03 Raw open 11 -> 9000 shares (lot-rounded).
    buy, sell = runner.result.fills
    assert (buy.side, buy.shares) == ("BUY", 9000)
    assert Decimal(str(buy.price)) == Decimal("11")
    # JAN04 is an explicit empty target; the sell executes at the Jan05 Raw open.
    assert (sell.side, sell.shares) == ("SELL", 9000)
    assert Decimal(str(sell.price)) == Decimal("13")
    assert manifest.final_positions == {}
    assert manifest.final_cash == q(Decimal("118000"))
    assert manifest.execution_semantics["decision_model"] == "selection_snapshot"
    assert manifest.execution_semantics["allocation_policy"] == "equal_weight"


def test_selection_stop_loss_exit_signal_is_audited_as_stop_loss(
    dual: DualSeriesFixture,
) -> None:
    """A declared stop-loss EXIT keeps STOP_LOSS through the whole audit chain.

    JAN02 selection -> 9000 shares bought at the JAN03 Raw open 11. JAN04 has an
    empty selection (normal target 0) plus a strategy stop-loss EXIT, so the
    JAN05 sell still executes at 13; only its declared exit reason changes.
    """
    dataset = _selection_dataset(
        (JAN02, JAN03, JAN04, JAN05),
        (
            Selection(JAN02, B0_LISTING, 1, 3.0),
            Selection(JAN03, B0_LISTING, 1, 3.0),
        ),
        (
            Signal(
                SRUN,
                B0_LISTING,
                JAN04,
                SignalAction.EXIT,
                reason="zscore_topn:stop_loss:pnl=-10.03%",
            ),
        ),
    )
    runner = _canonical(
        dual, _config(allocation=EqualWeightAllocation()), "canon-selection-stoploss"
    )
    manifest = runner.run(dataset, B0_START, B0_END)
    result = runner.result
    assert result is not None

    buy, sell = result.fills
    assert (buy.side, buy.shares) == ("BUY", 9000)
    assert (sell.side, sell.shares) == ("SELL", 9000)
    assert Decimal(str(sell.price)) == Decimal("13")

    assert len(result.exit_events) == 1
    event = result.exit_events[0]
    assert event.reason == EXIT_STOP_LOSS
    assert event.status == "complete"
    assert event.trigger_type == "gap"
    assert event.decision_date == 20240104

    # JAN04 is a halt: the pre-existing target-weight SELL attempt there is
    # REJECTED (NO_MARKET_DATA). The exit intent must not add a second *filled*
    # sell: plan_orders subtracts pending_exits from the rebalance symbol set.
    sell_orders = [
        o for o in result.orders
        if o.side == "SELL" and o.status in ("FILLED", "PARTIALLY_FILLED")
    ]
    assert len(sell_orders) == 1
    assert sell_orders[0].exit_event_id == event.exit_event_id
    assert sell_orders[0].decision_reason == EXIT_STOP_LOSS
    assert sell_orders[0].trigger_type == "gap"
    assert len([f for f in result.fills if f.side == "SELL"]) == 1

    assert len(result.trades) == 1
    assert result.trades[0].exit_reason == EXIT_STOP_LOSS
    assert manifest.exit_event_count == 1
    assert manifest.final_cash == q(Decimal("118000"))


def test_selection_dropped_from_target_exit_stays_target_weight(
    dual: DualSeriesFixture,
) -> None:
    """A plain top-N drop is NOT a stop loss and must not create an exit event."""
    dataset = _selection_dataset(
        (JAN02, JAN03, JAN04, JAN05),
        (
            Selection(JAN02, B0_LISTING, 1, 3.0),
            Selection(JAN03, B0_LISTING, 1, 3.0),
        ),
        (
            Signal(
                SRUN,
                B0_LISTING,
                JAN04,
                SignalAction.EXIT,
                reason="zscore_topn:dropped_from_target",
            ),
        ),
    )
    runner = _canonical(
        dual, _config(allocation=EqualWeightAllocation()), "canon-selection-drop"
    )
    runner.run(dataset, B0_START, B0_END)
    result = runner.result
    assert result is not None

    assert result.exit_events == []
    sell_orders = [
        o for o in result.orders
        if o.side == "SELL" and o.status in ("FILLED", "PARTIALLY_FILLED")
    ]
    assert len(sell_orders) == 1
    assert sell_orders[0].exit_event_id == ""
    assert sell_orders[0].decision_reason == ""
    assert sell_orders[0].trigger_type == ""
    assert len(result.trades) == 1
    assert result.trades[0].exit_reason == "TARGET_WEIGHT"


def test_an_explicit_empty_selection_day_does_not_trade(dual: DualSeriesFixture) -> None:
    dataset = _selection_dataset((JAN02,), ())
    runner = _canonical(
        dual, _config(allocation=EqualWeightAllocation()), "canon-empty-selection"
    )
    manifest = runner.run(dataset, B0_START, B0_END)

    assert manifest.fill_count == 0
    assert manifest.final_cash == q(INITIAL_CASH)
    assert manifest.final_positions == {}
    assert manifest.execution_semantics["decision_model"] == "selection_snapshot"


def test_selection_snapshot_refuses_entry_sizing_allocation(
    dual: DualSeriesFixture,
) -> None:
    dataset = _selection_dataset(
        (JAN02,), (Selection(JAN02, B0_LISTING, 1, 3.0),)
    )
    runner = _canonical(dual, _config(), "canon-selection-fixed")
    with pytest.raises(PreflightError, match="EqualWeightAllocation"):
        runner.run(dataset, B0_START, B0_END)


# --- 5. B0 separation and evidence survive the convergence -----------------


def test_research_and_execution_inputs_stay_separated(dual: DualSeriesFixture) -> None:
    runner = _canonical(dual, _config(), "canon-evidence")
    manifest = runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)

    assert manifest.input_separation == "dual_provenanced"
    assert manifest.research_fingerprint.source_product == SOURCE_HFQ
    assert manifest.execution_fingerprint.source_product == SOURCE_RAW
    assert manifest.research_fingerprint.content_hash != (
        manifest.execution_fingerprint.content_hash
    )
    assert manifest.execution_semantics["price_convention"] == (
        "hfq_research_raw_execution_raw_mark"
    )
    assert manifest.universe_size == 1


def test_unprovenanced_clock_is_rejected(dual: DualSeriesFixture) -> None:
    """The sealed-provenance gate still guards the canonical path."""
    unsealed = DailyClock(
        calendar=dual.calendar,
        bar_store=DailyBarStore(list(dual.raw_bars)),
        source_product=SOURCE_RAW,
        calendar_source="official",
    )
    runner = FixtureCanonicalPortfolioRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id="canon-unsealed",
        config=_config(),
        raw_execution_clock=unsealed,
    )
    with pytest.raises(ValueError, match="sealed provenance"):
        runner.run(_dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END)


# --- 6. the persisted event chain is complete and self-consistent ----------


def test_event_chain_is_complete_and_reconciles(dual: DualSeriesFixture) -> None:
    runner = _canonical(dual, _config(), "canon-chain")
    manifest = runner.run(
        _dataset(
            _signal(JAN02, SignalAction.ENTRY), _signal(JAN05, SignalAction.EXIT)
        ),
        B0_START,
        B0_END,
    )
    result = runner.result

    # every fact is present, not just counters
    assert result.orders and result.fills and result.trades
    assert result.ledger and result.equity_curve and result.positions
    assert manifest.order_count == len(result.orders)
    assert manifest.fill_count == len(result.fills)
    assert manifest.trade_count == len(result.trades)
    assert manifest.ledger_entry_count == len(result.ledger)
    assert manifest.equity_point_count == len(result.equity_curve)

    # every fill references an existing order and never overfills it
    orders = {o.order_id: o for o in result.orders}
    for fill in result.fills:
        assert fill.fill_id
        assert fill.order_id in orders
        assert fill.shares <= orders[fill.order_id].requested_shares
        assert orders[fill.order_id].filled_shares >= fill.shares

    # cash == initial + every cash ledger event (no unexplained residual)
    cash_events = sum(
        (Decimal(str(e.cash_delta)) for e in result.ledger if e.kind in ("BUY", "SELL")),
        Decimal("0"),
    )
    assert q(INITIAL_CASH + cash_events) == manifest.final_cash

    # equity == cash + position market value on the last official day
    last = result.equity_curve[-1]
    market_value = sum(
        (
            Decimal(str(s.market_value))
            for s in result.positions
            if s.date == last.date and s.shares > 0
        ),
        Decimal("0"),
    )
    assert q(Decimal(str(last.cash)) + market_value) == manifest.final_equity

    # trades are traceable to fills
    fill_trade_ids = {f.trade_id for f in result.fills if f.trade_id}
    assert {t.trade_id for t in result.trades} <= fill_trade_ids

    # official calendar drives time: one equity point per official day
    assert [p.date for p in result.equity_curve] == [
        20240102,
        20240103,
        20240104,
        20240105,
        20240108,
    ]
    halted = [s for s in result.positions if s.date == 20240104]
    assert halted and halted[0].price_stale is True  # stale mark, never fabricated


# --- 7. disclosure separates canonical from legacy semantics ---------------


def test_manifest_discloses_canonical_and_legacy_semantics(
    dual: DualSeriesFixture,
) -> None:
    canonical = _canonical(dual, _config(), "disclose-canonical")
    canonical_manifest = canonical.run(
        _dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END
    )
    legacy = FixturePortfolioBacktestRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id="disclose-legacy",
        raw_execution_clock=dual.execution_clock(),
    )
    legacy_manifest = legacy.run(
        _dataset(_signal(JAN02, SignalAction.ENTRY)), B0_START, B0_END
    )

    assert canonical_manifest.execution_engine.startswith("canonical-kernel-v")
    assert canonical_manifest.fill_policy  # kernel's own fill assumption text
    assert canonical_manifest.execution_semantics["allocation_policy"] == "fixed_shares"

    assert legacy_manifest.execution_engine == "legacy-minimal-fixed-lot"
    assert "zero" in str(legacy_manifest.execution_semantics["costs"])
    assert legacy_manifest.execution_engine != canonical_manifest.execution_engine

    # both serialize the disclosure
    for manifest in (canonical_manifest, legacy_manifest):
        payload = manifest.to_dict()
        assert payload["execution_engine"] == manifest.execution_engine
        assert payload["execution_semantics"] == manifest.execution_semantics
        assert payload["fill_policy"] == manifest.fill_policy


def test_ex_date_reference_price_replaces_previous_raw_close(dual: DualSeriesFixture) -> None:
    """The limit band on an ex-date uses the exchange reference price."""
    event = CorporateActionEvent(
        listing_id=B0_LISTING,
        ex_date=JAN03,
        kind=CASH_DIVIDEND,
        cash_per_share=1.0,
    )
    bars = build_kernel_bars(
        dual.execution_clock(),
        [JAN03],
        [B0_LISTING],
        {B0_LISTING: STAR_IDENTITY},
        corporate_actions=(event,),
    )
    bar = bars[20240103][B0_LISTING]
    assert bar.pre_close == 9.0  # 10.0 prior Raw close - 1.0 cash dividend


def test_suspension_fact_marks_the_execution_bar(dual: DualSeriesFixture) -> None:
    """A suspension interval is a market fact, not inferred from a missing bar."""

    class _SuspendedOnJan03:
        def is_suspended_on(self, listing_id: str, day: date) -> bool:
            return listing_id == B0_LISTING and day == JAN03

    bars = build_kernel_bars(
        dual.execution_clock(),
        [JAN02, JAN03],
        [B0_LISTING],
        {B0_LISTING: STAR_IDENTITY},
        suspension_facts=_SuspendedOnJan03(),
    )
    assert bars[20240102][B0_LISTING].is_suspended is False
    assert bars[20240103][B0_LISTING].is_suspended is True


# --- 8. optional next-day gap-up buy gate ----------------------------------


def test_gap_rule_semantics_absent_when_disabled() -> None:
    """Disabled rule must not add manifest keys (historical digests stay stable)."""
    rules = _config().semantics()["rules"]
    assert rules == {"enable_t_plus_1": True, "enable_st_filter": True}
    assert "max_gap_up_pct" not in rules
    assert "gap_basis" not in rules


def test_gap_rule_semantics_disclosed_when_enabled() -> None:
    rules = _config(rules=RuleSet(max_gap_up_pct=0.05)).semantics()["rules"]
    assert rules["enable_t_plus_1"] is True
    assert rules["enable_st_filter"] is True
    assert rules["max_gap_up_pct"] == 0.05
    assert rules["gap_basis"] == "raw_open_vs_raw_pre_close"


def test_gap_up_rule_rejects_buy_and_discloses_basis() -> None:
    """Jan03 Raw open 11 vs pre_close 10 (+10%) is refused at a 5% threshold."""
    research, execution, _ = _custom_clocks(
        {JAN02: ("10", "10", 1000), JAN03: ("11", "11", 1000)}
    )
    config = _config(rules=RuleSet(max_gap_up_pct=0.05))
    runner = _custom_runner(research, execution, "canon-gap-up", config)
    manifest = runner.run(
        _dataset(_signal(JAN02, SignalAction.ENTRY)), JAN02, JAN03
    )

    assert manifest.fill_count == 0
    assert (B0_LISTING, R_GAP_UP_TOO_HIGH) in runner.rejected_signals
    assert manifest.final_cash == q(INITIAL_CASH)
    assert manifest.final_positions == {}
    assert manifest.execution_semantics["rules"]["max_gap_up_pct"] == 0.05
    assert manifest.execution_semantics["rules"]["gap_basis"] == (
        "raw_open_vs_raw_pre_close"
    )


def test_gap_up_rule_does_not_block_sell() -> None:
    """At 0.05 the SELL leg is byte-identical to a run with the rule disabled.

    Entry executes at +0.4% (below the threshold); the exit executes at a
    +9.64% gap — a BUY on that day would be refused, but a SELL must not be.
    """
    research, execution, _ = _custom_clocks(
        {
            JAN02: ("10", "10", 1000),
            JAN03: ("10.04", "10.04", 1000),
            JAN04: ("11", "11", 1000),
        }
    )
    dataset = _dataset(
        _signal(JAN02, SignalAction.ENTRY), _signal(JAN03, SignalAction.EXIT)
    )

    baseline = _custom_runner(research, execution, "canon-gap-sell-off", _config())
    baseline.run(dataset, JAN02, JAN04)
    enabled = _custom_runner(
        research, execution, "canon-gap-sell-on",
        _config(rules=RuleSet(max_gap_up_pct=0.05)),
    )
    manifest = enabled.run(dataset, JAN02, JAN04)

    def fills(runner) -> list[tuple[str, int, Decimal]]:
        assert runner.result is not None
        return [
            (f.side, f.shares, Decimal(str(f.price))) for f in runner.result.fills
        ]

    assert manifest.fill_count == 2
    assert fills(enabled) == [
        ("BUY", 100, Decimal("10.04")),
        ("SELL", 100, Decimal("11")),
    ]
    assert fills(enabled) == fills(baseline)  # SELL unchanged at 0.05
    assert not [
        reason for _, reason in enabled.rejected_signals
        if reason == R_GAP_UP_TOO_HIGH
    ]
