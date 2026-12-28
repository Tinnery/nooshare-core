"""B0 acceptance: HFQ for research, Raw for fills/mark, official calendar, honest fingerprints."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.api import open_historical_session
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ, SOURCE_RAW
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from tests.backtest.builders.validated_test_runners import FixtureBacktestRunner
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_HALT_DAY,
    B0_LISTING,
    B0_START,
    DualSeriesFixture,
    build_dual_series_fixture,
)

SRUN = "srun-b0"
INITIAL_CASH = Decimal("100000")
JAN03 = date(2024, 1, 3)
JAN05 = date(2024, 1, 5)


@pytest.fixture
def dual() -> DualSeriesFixture:
    return build_dual_series_fixture()


def _dataset(action: SignalAction, day: date) -> SignalDataset:
    return SignalDataset.of(
        [Signal(SRUN, B0_LISTING, day, action)],
        strategy_run_id=SRUN,
    )


def _dual_runner(dual: DualSeriesFixture, run_id: str = "b0-run") -> BacktestRunner:
    """Runner wired with both inputs: HFQ research clock + Raw execution clock."""
    runner = FixtureBacktestRunner(
        clock=dual.research_clock(),
        listing_id=B0_LISTING,
        initial_cash=INITIAL_CASH,
        backtest_run_id=run_id,
    )
    assert hasattr(runner, "raw_execution_clock"), (
        "B0: runner must carry a separate Raw execution/mark input"
    )
    runner.raw_execution_clock = dual.execution_clock()
    return runner


def test_fill_uses_raw_open_not_hfq_open(dual: DualSeriesFixture) -> None:
    """Assertion 1: signal research reads HFQ; the fill price is the Raw next-day open."""
    session = open_historical_session(
        dual.research_clock(), B0_LISTING, B0_START, B0_END
    )
    research_context = next(iter(session))
    assert research_context.get_current_bar().close == Decimal("20")  # HFQ, not Raw=10

    runner = _dual_runner(dual)
    runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    fills = runner._last_executor.fills
    assert len(fills) == 1
    assert fills[0].fill_date == JAN03
    assert fills[0].price == Decimal("11")  # Raw open on Jan 03
    assert fills[0].price != Decimal("22")  # HFQ open on Jan 03


def test_final_mark_uses_raw_close_not_hfq_close(dual: DualSeriesFixture) -> None:
    """Assertion 2: final position is marked at Raw close, never HFQ close."""
    runner = _dual_runner(dual, "b0-mark")
    manifest = runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    assert manifest.final_positions[B0_LISTING].quantity == 100
    # cash = 100000 - 100*11 = 98900 ; Raw mark = 100*14
    assert manifest.final_equity == Decimal("100300")
    # HFQ mark (100*28) would have produced 101700 — must not be used.
    assert manifest.final_equity != Decimal("101700")


def test_halted_official_day_reports_not_executed_without_skipping(
    dual: DualSeriesFixture,
) -> None:
    """Assertion 3: a missing bar on an official trading day is reported, not skipped."""
    assert B0_HALT_DAY in dual.calendar
    assert dual.execution_clock().bar_store.get_bar(B0_LISTING, B0_HALT_DAY) is None

    clock = dual.execution_clock()  # official calendar includes the halt gap
    runner = FixtureBacktestRunner(
        clock=clock,
        listing_id=B0_LISTING,
        initial_cash=INITIAL_CASH,
        backtest_run_id="b0-halt",
    )
    manifest = runner.run(_dataset(SignalAction.ENTRY, JAN03), B0_START, B0_END)
    assert manifest.fill_count == 0
    assert manifest.rejected_count == 1
    assert runner._last_executor.rejected[0][1] == "no_raw_bar_on_next_trading_day"
    # It must not jump to the next visible bar on Jan 05 (Raw open 13).
    assert all(f.fill_date != JAN05 for f in runner._last_executor.fills)


def test_fingerprints_reflect_actual_sources(dual: DualSeriesFixture) -> None:
    """Assertion 4: provenance comes from loaded data, even if the caller label is wrong."""
    research = dual.research_clock()
    execution = dual.execution_clock()
    assert hasattr(research, "source_product"), (
        "B0: a loaded clock must carry the source product it was built from"
    )
    # Deliberately pass swapped labels: actual data must win over the caller label.
    research_fp = open_historical_session(
        research, B0_LISTING, B0_START, B0_END, SOURCE_RAW
    ).input_fingerprint()
    execution_fp = open_historical_session(
        execution, B0_LISTING, B0_START, B0_END, SOURCE_HFQ
    ).input_fingerprint()
    assert research_fp.source_product == SOURCE_HFQ
    assert execution_fp.source_product == SOURCE_RAW
    assert research_fp.content_hash != execution_fp.content_hash

    runner = _dual_runner(dual, "b0-fp")
    manifest = runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    assert {fp.source_product for fp in manifest.input_fingerprints} == {
        SOURCE_RAW,
        SOURCE_HFQ,
    }


def test_hfq_only_clock_cannot_fund_execution(dual: DualSeriesFixture) -> None:
    """Guard: an HFQ research clock alone must be refused for fills and mark."""
    runner = FixtureBacktestRunner(
        clock=dual.research_clock(),
        listing_id=B0_LISTING,
        initial_cash=INITIAL_CASH,
        backtest_run_id="b0-hfq-only",
    )
    with pytest.raises(ValueError, match="raw_execution_clock"):
        runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)


def test_bar_derived_calendar_is_rejected(dual: DualSeriesFixture) -> None:
    """Guard: a calendar inferred from bars cannot drive official-day execution."""
    clock = dual.clock_for(dual.raw_bars, SOURCE_RAW, calendar_source="bars")
    runner = FixtureBacktestRunner(
        clock=clock,
        listing_id=B0_LISTING,
        initial_cash=INITIAL_CASH,
        backtest_run_id="b0-bars-calendar",
    )
    with pytest.raises(ValueError, match="bar-derived trading calendar"):
        runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)


def test_multi_listing_dual_inputs_use_raw_for_fill_and_mark(
    dual: DualSeriesFixture,
) -> None:
    """Guard: the multi-security path honors the same B0 Raw execution contract."""
    from tests.backtest.builders.validated_test_runners import FixturePortfolioBacktestRunner
    from nooshare_core.backtest.historical_runtime.universe import Universe

    runner = FixturePortfolioBacktestRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id="b0-multi",
        raw_execution_clock=dual.execution_clock(),
    )
    manifest = runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    assert runner._last_executor.fills[0].price == Decimal("11")
    assert manifest.final_equity == Decimal("100300")
    assert {fp.source_product for fp in manifest.input_fingerprints} == {
        SOURCE_RAW,
        SOURCE_HFQ,
    }


def test_research_session_default_remains_hfq() -> None:
    """Guard: the public research API stays HFQ; B0 only changes execution inputs."""
    import inspect

    from nooshare_core.backtest.historical_runtime.api import open_market_session

    default_source = inspect.signature(open_market_session).parameters["source_product"].default
    assert default_source == SOURCE_HFQ


def _unprovenanced_clock(
    dual: DualSeriesFixture,
    *,
    source_product: str | None = None,
    calendar_source: str = "explicit",
    drop_halt: bool = False,
    sealed: bool = False,
):
    """Rebuild the HFQ fixture clock with caller-controlled provenance labels."""
    from nooshare_core.backtest.historical_runtime.clock import (
        DailyBarStore,
        DailyClock,
        TradingCalendar,
    )

    days = list(dual.calendar.trading_days)
    if drop_halt:
        days = [d for d in days if d != B0_HALT_DAY]
    from tests.backtest.builders.trusted_clock_factory import seal_test_clock

    clock = DailyClock(
        calendar=TradingCalendar(days),
        bar_store=DailyBarStore(list(dual.hfq_bars)),
        source_product=source_product,
        calendar_source=calendar_source,
    )
    return seal_test_clock(clock) if sealed else clock


def test_unprovenanced_hfq_clock_requires_explicit_opt_in(dual: DualSeriesFixture) -> None:
    """QA bypass B: a hand-built clock with no seal must be rejected, whatever its labels."""
    runner = FixtureBacktestRunner(
        _unprovenanced_clock(dual, calendar_source="official"),
        B0_LISTING,
        INITIAL_CASH,
        "b0-no-provenance",
    )
    with pytest.raises(ValueError, match="sealed provenance"):
        runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)


def test_forged_raw_label_requires_explicit_opt_in(dual: DualSeriesFixture) -> None:
    """QA bypass C: a forged Raw label with no seal must not authorize execution."""
    runner = FixtureBacktestRunner(
        _unprovenanced_clock(dual, source_product=SOURCE_RAW, calendar_source="official"),
        B0_LISTING,
        INITIAL_CASH,
        "b0-forged-label",
    )
    with pytest.raises(ValueError, match="sealed provenance"):
        runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)


def test_bar_derived_calendar_cannot_fill_across_halt(dual: DualSeriesFixture) -> None:
    """QA bypass 2: a calendar with the halt removed must not be trusted for execution."""
    runner = FixtureBacktestRunner(
        _unprovenanced_clock(dual, drop_halt=True, sealed=True),
        B0_LISTING,
        INITIAL_CASH,
        "b0-bar-calendar",
    )
    with pytest.raises(ValueError, match="official trading calendar"):
        runner.run(_dataset(SignalAction.ENTRY, JAN03), B0_START, B0_END)


def test_opt_in_does_not_allow_bar_derived_calendar(dual: DualSeriesFixture) -> None:
    """Calendar provenance comes from the seal; a bars-labeled seal stays unauthorized."""
    runner = FixtureBacktestRunner(
        _unprovenanced_clock(dual, drop_halt=True, sealed=True),
        B0_LISTING,
        INITIAL_CASH,
        "b0-opt-in-calendar",
    )
    with pytest.raises(ValueError, match="official trading calendar"):
        runner.run(_dataset(SignalAction.ENTRY, JAN03), B0_START, B0_END)


def test_opt_in_unprovenanced_fingerprint_is_unknown(dual: DualSeriesFixture) -> None:
    """A fixture clock sealed as unknown must keep the unknown label, never Raw."""
    clock = _unprovenanced_clock(
        dual, calendar_source="official", drop_halt=False, sealed=True
    )
    runner = FixtureBacktestRunner(
        clock, B0_LISTING, INITIAL_CASH, "b0-unknown"
    )
    manifest = runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    assert manifest.input_fingerprints
    assert manifest.input_fingerprints[0].source_product == "unknown"


def test_public_session_never_relabels_unprovenanced_bars() -> None:
    """Any path, including the public session, must label unprovenanced input unknown."""
    from nooshare_core.backtest.historical_runtime.clock import DailyClock
    from tests.backtest.historical_runtime.conftest import build_clock

    clock = build_clock(
        {
            B0_START: ("10", "11", "9", "10", 1000),
            JAN03: ("11", "12", "10", "11", 1000),
        }
    )
    assert isinstance(clock, DailyClock)
    fp = open_historical_session(
        clock, B0_LISTING, B0_START, JAN03, SOURCE_RAW
    ).input_fingerprint()
    assert fp.source_product == "unknown"


def test_single_clock_manifest_declares_legacy_separation(dual: DualSeriesFixture) -> None:
    """A single-input run must state that no independent research input exists."""
    runner = FixtureBacktestRunner(
        dual.execution_clock(),
        B0_LISTING,
        INITIAL_CASH,
        "b0-single-sep",
    )
    manifest = runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    assert manifest.research_fingerprint is None
    assert manifest.input_separation == "single_legacy"
    assert manifest.to_dict()["input_separation"] == "single_legacy"


def test_dual_clock_manifest_declares_dual_separation(dual: DualSeriesFixture) -> None:
    """A dual-input run must state that both provenanced inputs were fingerprinted."""
    runner = _dual_runner(dual, "b0-dual-sep")
    manifest = runner.run(_dataset(SignalAction.ENTRY, B0_START), B0_START, B0_END)
    assert manifest.research_fingerprint is not None
    assert manifest.input_separation == "dual_provenanced"
