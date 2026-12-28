"""Plugin Contract v3 at the kernel: Dataset + ``manage_positions`` -> TargetPortfolio.

These tests run the production ``CanonicalPortfolioRunner`` (through the
test_fixture-sealed runner subclass) with a portfolio-aware plugin and pin:

  * Preflight: a v1/v2 or contract-less StrategyRun, or a plugin without the
    member, is refused — never probed with getattr;
  * the plugin receives an HONEST context (real calendar, real HFQ bar history)
    and a deeply frozen snapshot on the Raw ledger basis;
  * Signal / Trade Intent / Order stay separate: ENTRY only from the frozen
    dataset, EXIT/HOLD from the plugin, Orders only from the kernel;
  * every intent is accounted for (executed, skipped, rejected, override).

Fixture semantics (tests/builders/b0_market_inputs.py):
  official days  Jan02 Jan03 Jan04(halt) Jan05 Jan08
  Raw            o10    o11   --          o13   o14   (close 10/11/-/13/14)
  HFQ            2x Raw
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict, dataclass, field
from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.manifest import Replayability
from nooshare_core.backtest.historical_runtime.models import (
    IntentType,
    Order,
    OrderSide,
    PositionView,
    Signal,
    SignalAction,
    StrategyRunRef,
    TradeIntent,
)
from nooshare_core.backtest.historical_runtime.plugin import PluginContractViolation
from nooshare_core.backtest.historical_runtime.runner import PreflightError
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_LISTING,
    B0_START,
    DualSeriesFixture,
    build_dual_series_fixture,
)
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

SRUN = "srun-v3"
INITIAL_CASH = Decimal("100000")
JAN02, JAN03, JAN04, JAN05, JAN08 = (
    date(2024, 1, 2),
    date(2024, 1, 3),
    date(2024, 1, 4),
    date(2024, 1, 5),
    date(2024, 1, 8),
)
STAR_IDENTITY = ListingIdentity(listing_id=B0_LISTING, exchange="sh", symbol_code="688001")


@dataclass
class RecordingPlugin:
    """A portfolio-aware plugin that returns a scripted intent per decision day.

    ``script``: decision day -> intents. Everything the Host hands in is kept
    in ``calls`` so a test can assert on the exact context / snapshot shape.
    """

    script: dict[date, list[object]] = field(default_factory=dict)
    calls: list[tuple[date, object, object]] = field(default_factory=list)
    id: str = "fixture-thesis"
    version: str = "0.1.0"

    def plugin_id(self) -> str:
        return self.id

    def plugin_version(self) -> str:
        return self.version

    def generate_signals(self, context):  # pragma: no cover - never called by the Host
        raise AssertionError("the Host must never call generate_signals")

    def manage_positions(self, context, portfolio_snapshot):
        self.calls.append((context.as_of_date, context, portfolio_snapshot))
        return list(self.script.get(context.as_of_date, []))


FACTORY_PARAMS = {"exit_on": "2024-01-05", "top_n": 3, "nested": {"a": [1, 2]}}


def _ref(dataset: SignalDataset, contract_version: str | None = "3") -> StrategyRunRef:
    """A StrategyRun identity whose dataset hash is the real one (Preflight)."""
    return StrategyRunRef(
        strategy_run_id=SRUN,
        schema_version=dataset.schema_version,
        content_hash=dataset.content_hash(),
        plugin_artifact_hash="a" * 64,
        strategy_repo_commit="b" * 40,
        contract_version=contract_version,
        plugin_id="fixture-thesis",
        plugin_version="0.1.0",
    )


def _run(runner, dataset, plugin, contract_version: str | None = "3"):
    # A plugin only reaches the kernel under the manage_positions exit policy,
    # and a plugin-driven run must record the params its factory was built with.
    return runner.run(
        dataset, B0_START, B0_END, _ref(dataset, contract_version), plugin,
        strategy_run_params=FACTORY_PARAMS,
    )


def _dataset(*signals: Signal) -> SignalDataset:
    return SignalDataset.of(list(signals), strategy_run_id=SRUN)


def _signal(day: date, action: SignalAction, listing_id: str = B0_LISTING) -> Signal:
    return Signal(SRUN, listing_id, day, action)


def _runner(dual: DualSeriesFixture, run_id: str) -> FixtureCanonicalPortfolioRunner:
    return FixtureCanonicalPortfolioRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id=run_id,
        config=KernelExecutionConfig(
            allocation=FixedSharesAllocation(100),
            cost_model=CostModel(0.0, 0.0, 0.0, 0.0),
            listing_identities={B0_LISTING: STAR_IDENTITY},
            exit_policy="manage_positions",
        ),
        raw_execution_clock=dual.execution_clock(),
    )


def _entry_only() -> SignalDataset:
    return _dataset(_signal(JAN02, SignalAction.ENTRY))


@pytest.fixture
def dual() -> DualSeriesFixture:
    return build_dual_series_fixture()


# --- Preflight: incompatible / unverifiable plugins are refused -------------


def test_v2_strategy_run_cannot_drive_a_portfolio_aware_run(dual: DualSeriesFixture) -> None:
    plugin = RecordingPlugin(script={JAN05: [TradeIntent(IntentType.EXIT, B0_LISTING)]})
    with pytest.raises(PreflightError, match="predates manage_positions"):
        _run(_runner(dual, "v3-v2-ref"), _entry_only(), plugin, "2")
    assert plugin.calls == []  # never probed, never called


def test_missing_contract_version_is_not_treated_as_v1(dual: DualSeriesFixture) -> None:
    plugin = RecordingPlugin()
    with pytest.raises(PreflightError, match="no plugin contract_version"):
        _run(_runner(dual, "v3-no-contract"), _entry_only(), plugin, None)
    assert plugin.calls == []


def test_newer_contract_version_is_refused(dual: DualSeriesFixture) -> None:
    with pytest.raises(PreflightError, match="not supported"):
        _run(_runner(dual, "v3-future"), _entry_only(), RecordingPlugin(), "4")


def test_plugin_without_the_member_is_refused_not_probed(dual: DualSeriesFixture) -> None:
    class SignalOnly:
        def plugin_id(self) -> str:
            return "fixture-thesis"

        def plugin_version(self) -> str:
            return "0.1.0"

        def generate_signals(self, context):
            return []

    with pytest.raises(PreflightError, match="does not implement manage_positions"):
        _run(_runner(dual, "v3-signal-only"), _entry_only(), SignalOnly())


def test_intent_enum_has_no_entry_member() -> None:
    """manage_positions expresses EXIT / HOLD only; it cannot open a position."""
    assert {member.name for member in IntentType} == {"EXIT", "HOLD"}


# --- Honest context and frozen snapshot --------------------------------------


def test_plugin_receives_real_calendar_history_and_frozen_raw_snapshot(
    dual: DualSeriesFixture,
) -> None:
    plugin = RecordingPlugin()
    runner = _runner(dual, "v3-context")
    _run(runner, _entry_only(), plugin)

    days = [day for day, _, _ in plugin.calls]
    assert days == [JAN02, JAN03, JAN04, JAN05, JAN08]  # every official day, halt included

    context_on_jan05 = next(c for d, c, _ in plugin.calls if d == JAN05)
    # Real bar history from the HFQ research clock: Jan02, Jan03, Jan05 (Jan04 halted).
    bars = context_on_jan05.get_bars(B0_LISTING)
    assert [bar.trade_date for bar in bars] == [JAN02, JAN03, JAN05]
    assert [bar.close for bar in bars] == [Decimal("20"), Decimal("22"), Decimal("26")]
    assert context_on_jan05.get_close_series(B0_LISTING, lookback=2) == [
        (JAN03, 22.0),
        (JAN05, 26.0),
    ]
    assert context_on_jan05.is_tradable(B0_LISTING) is True
    # Real calendar, not stubs.
    assert context_on_jan05.next_trading_day() == JAN08
    assert context_on_jan05.trading_days_since(JAN02) == 3  # Jan03, Jan04, Jan05
    context_on_jan08 = next(c for d, c, _ in plugin.calls if d == JAN08)
    assert context_on_jan08.next_trading_day() is None  # the calendar genuinely ends
    halt_context = next(c for d, c, _ in plugin.calls if d == JAN04)
    assert halt_context.is_tradable(B0_LISTING) is False
    assert halt_context.get_current_bar(B0_LISTING) is None

    snapshot = next(s for d, _, s in plugin.calls if d == JAN05)
    assert snapshot.snapshot_date == JAN05
    assert snapshot.backtest_run_id == "v3-context"
    position = snapshot.positions[B0_LISTING]
    assert isinstance(position, PositionView)
    # Raw ledger basis (bought at the Jan03 Raw open 11), never the HFQ series.
    assert position.quantity == 100
    assert position.average_cost == Decimal("11")
    assert position.first_entry_price == Decimal("11")
    assert position.first_entry_date == JAN03
    assert position.mark_price == Decimal("13")  # Jan05 Raw close, not 26
    assert position.market_value() == Decimal("1300")
    assert position.unrealized_pnl() == Decimal("200")
    assert position.sellable_shares == 100  # bought Jan03 -> sellable from Jan04 on
    assert position.realized_pnl is None  # not handed out by the Host, not faked as 0
    assert snapshot.cash == Decimal("98900")
    # Deeply frozen: the plugin cannot mutate the account view.
    with pytest.raises(TypeError):
        snapshot.positions[B0_LISTING] = position  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        position.quantity = 999  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.cash = Decimal("1")  # type: ignore[misc]
    # No position yet on the entry decision day: the snapshot is honestly empty.
    jan02_snapshot = next(s for d, _, s in plugin.calls if d == JAN02)
    assert dict(jan02_snapshot.positions) == {}
    assert jan02_snapshot.cash == INITIAL_CASH


# --- Signal / Trade Intent / Order separation --------------------------------


def test_plugin_returning_an_order_is_a_contract_violation(dual: DualSeriesFixture) -> None:
    order = Order(
        order_id="o1",
        backtest_run_id="v3-order",
        listing_id=B0_LISTING,
        side=OrderSide.SELL,
        quantity=100,
        order_date=JAN05,
        eligible_date=JAN08,
    )
    plugin = RecordingPlugin(script={JAN05: [order]})
    with pytest.raises(PluginContractViolation, match="only TradeIntent"):
        _run(_runner(dual, "v3-order"), _entry_only(), plugin)


def test_entries_come_only_from_the_frozen_dataset(dual: DualSeriesFixture) -> None:
    """A plugin that only HOLDs reproduces the signal-only run exactly."""
    baseline_runner = _runner(dual, "v3-baseline")
    baseline = baseline_runner.run(_entry_only(), B0_START, B0_END, _ref(_entry_only()))
    plugin = RecordingPlugin(
        script={JAN03: [TradeIntent(IntentType.HOLD, B0_LISTING)],
                JAN05: [TradeIntent(IntentType.HOLD, B0_LISTING, "trend intact")]}
    )
    runner = _runner(dual, "v3-hold")
    manifest = _run(runner, _entry_only(), plugin)

    assert baseline_runner.result is not None and runner.result is not None
    assert manifest.final_cash == baseline.final_cash
    assert manifest.final_equity == baseline.final_equity
    assert manifest.fill_count == baseline.fill_count == 1
    def _economic(fill):
        # Fill / order / trade ids are per-run UUIDs; everything else is a result.
        return {k: v for k, v in asdict(fill).items() if not k.endswith("_id")}

    assert [_economic(f) for f in runner.result.fills] == [
        _economic(f) for f in baseline_runner.result.fills
    ]
    assert manifest.execution_semantics["decision_model"] == "signal_events+manage_positions"
    disclosure = manifest.execution_semantics["plugin"]
    assert disclosure["plugin_id"] == "fixture-thesis"
    assert disclosure["contract_version"] == "3"
    assert disclosure["intents"] == {"hold_hold": 2}
    # Jan02: nothing to hold yet -> recorded, not an error.
    assert len(plugin.calls) == 5


def test_exit_intent_closes_the_position_through_the_kernel(dual: DualSeriesFixture) -> None:
    plugin = RecordingPlugin(
        script={JAN05: [TradeIntent(IntentType.EXIT, B0_LISTING, "STOP_LOSS:pnl=-4%")]}
    )
    runner = _runner(dual, "v3-exit")
    manifest = _run(runner, _entry_only(), plugin)
    result = runner.result
    assert result is not None

    # Decision at Jan05 close -> SELL on Jan08 at the Raw open 14; 100 shares.
    assert manifest.fill_count == 2
    sell = result.fills[1]
    assert sell.date == 20240108
    assert sell.shares == 100
    assert Decimal(str(sell.price)) == Decimal("14")
    assert manifest.final_positions == {}
    assert manifest.final_cash == Decimal("100300")  # 100000 - 1100 + 1400, zero costs
    assert manifest.exit_event_count == 1
    assert result.exit_events[0].reason == "STOP_LOSS:pnl=-4%"  # plugin reason is the audit fact
    assert manifest.execution_semantics["plugin"]["intents"] == {"exit_exit": 1}
    assert manifest.rejected_count == 0


def test_exit_without_position_is_recorded_not_executed(dual: DualSeriesFixture) -> None:
    plugin = RecordingPlugin(
        script={JAN02: [TradeIntent(IntentType.EXIT, B0_LISTING, "too early")]}
    )
    runner = _runner(dual, "v3-exit-no-pos")
    manifest = _run(runner, _entry_only(), plugin)
    assert manifest.fill_count == 1
    assert manifest.exit_event_count == 0
    assert ("exit_without_position" in [reason for _, reason in runner.rejected_signals])
    assert manifest.execution_semantics["plugin"]["intents"] == {
        "exit_exit_without_position": 1
    }


def test_out_of_universe_intent_is_rejected(dual: DualSeriesFixture) -> None:
    plugin = RecordingPlugin(script={JAN05: [TradeIntent(IntentType.EXIT, "999999.SZ")]})
    runner = _runner(dual, "v3-oou")
    manifest = _run(runner, _entry_only(), plugin)
    assert manifest.fill_count == 1  # position untouched
    assert ("999999.SZ", "listing_not_in_universe") in runner.rejected_signals


def test_plugin_exit_overrides_same_day_dataset_reentry(dual: DualSeriesFixture) -> None:
    """Dataset says ENTRY again on Jan05 while held; the plugin says EXIT: EXIT wins."""
    dataset = _dataset(_signal(JAN02, SignalAction.ENTRY), _signal(JAN05, SignalAction.ENTRY))
    plugin = RecordingPlugin(script={JAN05: [TradeIntent(IntentType.EXIT, B0_LISTING)]})
    runner = _runner(dual, "v3-override")
    manifest = _run(runner, dataset, plugin)
    # One intent, one final outcome: it was carried as an exit AND it displaced
    # the dataset's same-day ENTRY — disclosed, not silently dropped.
    assert manifest.execution_semantics["plugin"]["intents"] == {
        "exit_exit_overrides_entry": 1
    }
    assert manifest.final_positions == {}


def test_dataset_exit_and_plugin_hold_for_same_listing_exit_wins(
    dual: DualSeriesFixture,
) -> None:
    dataset = _dataset(_signal(JAN02, SignalAction.ENTRY), _signal(JAN05, SignalAction.EXIT))
    plugin = RecordingPlugin(script={JAN05: [TradeIntent(IntentType.HOLD, B0_LISTING)]})
    runner = _runner(dual, "v3-ds-exit")
    manifest = _run(runner, dataset, plugin)
    assert manifest.final_positions == {}
    assert manifest.exit_event_count == 1


# --- Evidence: intents are frozen, artifact stays a reference until embedded --


def test_intent_log_is_frozen_in_the_evidence_bundle(dual: DualSeriesFixture) -> None:
    plugin = RecordingPlugin(
        script={JAN05: [TradeIntent(IntentType.EXIT, B0_LISTING, "take profit")]}
    )
    runner = _runner(dual, "v3-evidence")
    manifest = _run(runner, _entry_only(), plugin)
    bundle = manifest.input_evidence_bundle
    assert bundle is not None
    items = {item["name"]: item for item in bundle["items"]}
    intents = items["plugin_intents"]
    assert intents["row_count"] == 1
    record = runner.intent_log[0]
    assert record.to_dict() == {
        "decision_date": "2024-01-05",
        "listing_id": B0_LISTING,
        "intent_type": "EXIT",
        "reason": "take profit",
        "outcome": "exit",
    }
    # The artifact is pinned by digest but its bytes are not embedded by the
    # runner: hash alone keeps the run LIMITED.
    artifact = items["plugin_artifact"]
    assert artifact["content"] is None
    assert artifact["content_sha256"] == "a" * 64
    assert manifest.replayability == Replayability.LIMITED
    assert bundle["limitations"] == ["plugin_artifact: not recoverable"]
    assert manifest.execution_semantics["plugin"]["plugin_artifact_hash"] == "a" * 64


def test_signal_only_run_is_unchanged_and_fully_replayable(dual: DualSeriesFixture) -> None:
    manifest = _runner(dual, "signal-only").run(
        _entry_only(), B0_START, B0_END, _ref(_entry_only())
    )
    assert manifest.execution_semantics["decision_model"] == "signal_events"
    assert "plugin" not in manifest.execution_semantics
    bundle = manifest.input_evidence_bundle
    assert bundle is not None
    assert {item["name"] for item in bundle["items"]} >= {
        "signal_dataset", "research_bars_hfq", "execution_bars_raw",
        "trading_calendar", "execution_config", "strategy_run_ref",
    }
    assert "plugin_artifact" not in {item["name"] for item in bundle["items"]}
    assert manifest.replayability == Replayability.FULL
