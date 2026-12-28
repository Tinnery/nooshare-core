"""Backtest Read API contract: pinned row keys, paging, read-only guarantees.

The read API is what Studio consumes, so its row shape is a contract, not an
implementation detail. These tests pin the exact key set of every endpoint
against real published rows in PostgreSQL, and assert the layer cannot be used to
write.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import psycopg
import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.historical_runtime import read_api
from nooshare_core.backtest.historical_runtime.evaluation_store import (
    publish_signal_evaluation,
)
from nooshare_core.backtest.historical_runtime.execution_facts import publish_run
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.signal_evaluation import (
    EvaluationConfig,
    evaluate_signal_dataset,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.historical_runtime.validation import validate_result
from tests.backtest.builders.b0_market_inputs import B0_END, B0_START, build_dual_series_fixture
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

SRUN = "srun-read-api"
LISTING = str(uuid.uuid5(uuid.NAMESPACE_URL, "read-api-listing"))
INITIAL_CASH = Decimal("100000")
ZERO_COSTS = CostModel(0.0, 0.0, 0.0, 0.0)


def _publish_run(db_url: str) -> tuple[str, str]:
    """Publish one canonical run (entry + exit) and return (strategy, run) ids."""
    from dataclasses import replace

    dual = build_dual_series_fixture()
    raw = tuple(replace(b, listing_id=LISTING) for b in dual.raw_bars)
    hfq = tuple(replace(b, listing_id=LISTING) for b in dual.hfq_bars)
    runner = FixtureCanonicalPortfolioRunner(
        clock=dual.clock_for(hfq, "market.daily_bar_hfq"),
        universe=Universe.of([LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id=f"bt-read-{uuid.uuid4().hex[:8]}",
        config=KernelExecutionConfig(
            allocation=FixedSharesAllocation(100),
            cost_model=ZERO_COSTS,
            listing_identities={
                LISTING: ListingIdentity(LISTING, exchange="sh", symbol_code="688001")
            },
        ),
        raw_execution_clock=dual.clock_for(raw, "market.daily_bar"),
    )
    dataset = SignalDataset.of(
        [
            Signal(SRUN, LISTING, date(2024, 1, 2), SignalAction.ENTRY),
            Signal(SRUN, LISTING, date(2024, 1, 5), SignalAction.EXIT),
        ],
        strategy_run_id=SRUN,
    )
    manifest = runner.run(dataset, B0_START, B0_END)
    assert runner.result is not None
    checks = validate_result(
        runner.result,
        initial_cash=manifest.initial_cash,
        final_cash=manifest.final_cash,
        final_equity=manifest.final_equity,
    )
    publish_run(db_url, runner.build_backtest_run(manifest), manifest, runner.result, checks)
    return SRUN, manifest.backtest_run_id


@pytest.fixture
def published(require_database: str):
    db_url = require_database
    strategy_run_id, run_id = _publish_run(db_url)
    evaluation_id = f"eval-read-{uuid.uuid4().hex[:8]}"
    dual = build_dual_series_fixture()
    from dataclasses import replace

    hfq = tuple(replace(b, listing_id=LISTING) for b in dual.hfq_bars)
    dataset = SignalDataset.of(
        [Signal(SRUN, LISTING, date(2024, 1, 2), SignalAction.ENTRY)],
        strategy_run_id=SRUN,
    )
    evaluation = evaluate_signal_dataset(
        dataset,
        dual.clock_for(hfq, "market.daily_bar_hfq"),
        evaluation_run_id=evaluation_id,
        config=EvaluationConfig(horizons=(1, 2, 3)),
        universe=Universe.of([LISTING]),
        start_date=B0_START,
        end_date=B0_END,
    )
    publish_signal_evaluation(db_url, evaluation)
    try:
        yield db_url, strategy_run_id, run_id, evaluation_id
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM backtest.backtest_run WHERE backtest_run_id = %s", (run_id,)
            )
            conn.execute(
                "DELETE FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (evaluation_id,),
            )
            conn.commit()


def test_run_list_and_detail_contract(published) -> None:
    db_url, strategy_run_id, run_id, _ = published
    page = read_api.list_backtest_runs(db_url, strategy_run_id=strategy_run_id, limit=50)
    assert page.returned >= 1
    row = next(item for item in page.items if item["backtest_run_id"] == run_id)
    assert set(row) == set(read_api.RUN_SUMMARY_COLUMNS)
    # Decimal comes back as a string, dates as ISO — never recomputed
    assert isinstance(row["initial_cash"], str)
    assert row["start_date"] == B0_START.isoformat()

    detail = read_api.get_backtest_run(db_url, run_id)
    assert detail is not None
    assert detail["execution_engine"].startswith("canonical-kernel-v")
    assert detail["execution_semantics"]["allocation_policy"] == "fixed_shares"
    assert detail["order_count"] == 2 and detail["fill_count"] == 2
    assert detail["trade_count"] == 1 and detail["exit_event_count"] == 1
    manifest = read_api.get_run_manifest(db_url, run_id)
    assert manifest is not None
    assert manifest["manifest"]["input_separation"] == "dual_provenanced"
    assert read_api.get_backtest_run(db_url, "no-such-run") is None


def test_every_fact_endpoint_pins_its_row_keys(published) -> None:
    db_url, _, run_id, _ = published
    counts = read_api.count_execution_facts(db_url, run_id)
    assert counts["orders"] == 2 and counts["fills"] == 2
    assert counts["equity"] == 5 and counts["validations"] == 9

    expected_keys = {
        "orders": read_api.ORDER_COLUMNS,
        "fills": read_api.FILL_COLUMNS,
        "trades": read_api.TRADE_COLUMNS,
        "exit_events": read_api.EXIT_EVENT_COLUMNS,
        "cash_ledger": read_api.CASH_COLUMNS,
        "positions": read_api.POSITION_COLUMNS,
        "equity": read_api.EQUITY_COLUMNS,
        "deviations": read_api.DEVIATION_COLUMNS,
        "validations": read_api.VALIDATION_COLUMNS,
        "allocations": read_api.ALLOCATION_COLUMNS,
    }
    for fact, columns in expected_keys.items():
        page = read_api.list_execution_facts(db_url, run_id, fact, limit=100)
        assert page.returned == counts[fact], fact
        for item in page.items:
            assert tuple(item.keys()) == columns, fact

    fills = read_api.list_execution_facts(db_url, run_id, "fills").items
    assert [(f["side"], f["shares"], Decimal(f["price"])) for f in fills] == [
        ("BUY", 100, Decimal("11")),
        ("SELL", 100, Decimal("14")),
    ]
    validations = read_api.list_execution_facts(db_url, run_id, "validations").items
    assert {v["status"] for v in validations} == {"PASS"}
    # stale marking on the bar-less official day is visible to a reader
    positions = read_api.list_execution_facts(db_url, run_id, "positions").items
    assert any(p["price_stale"] for p in positions)


def test_paging_is_stable_and_bounded(published) -> None:
    db_url, _, run_id, _ = published
    first = read_api.list_execution_facts(db_url, run_id, "cash_ledger", limit=2, offset=0)
    second = read_api.list_execution_facts(db_url, run_id, "cash_ledger", limit=2, offset=2)
    assert first.returned == 2 and second.returned == 2
    assert [r["seq"] for r in first.items] == [0, 1]
    assert [r["seq"] for r in second.items] == [2, 3]

    clamped = read_api.list_execution_facts(db_url, run_id, "cash_ledger", limit=10_000)
    assert clamped.limit == read_api.MAX_PAGE_SIZE


def test_unknown_fact_and_filter_are_errors_not_empty_pages(published) -> None:
    db_url, _, run_id, _ = published
    with pytest.raises(ValueError, match="unknown fact"):
        read_api.list_execution_facts(db_url, run_id, "profits")
    with pytest.raises(ValueError, match="cannot be filtered"):
        read_api.list_execution_facts(db_url, run_id, "equity", filters={"status": "PASS"})


def test_signal_evaluation_read_contract(published) -> None:
    db_url, _, _, evaluation_id = published
    page = read_api.list_signal_evaluations(db_url, limit=50)
    assert any(item["evaluation_run_id"] == evaluation_id for item in page.items)

    detail = read_api.get_signal_evaluation(db_url, evaluation_id)
    assert detail is not None
    assert detail["price_convention"] == "hfq_research"
    assert detail["reference_basis"] == "decision_close"
    assert detail["start_date"] == B0_START.isoformat()
    assert detail["end_date"] == B0_END.isoformat()
    assert detail["observation_start_date"] == B0_START.isoformat()
    assert detail["observation_end_date"] == B0_END.isoformat()
    assert detail["horizons"] == [1, 2, 3]
    assert [s["horizon_days"] for s in detail["summaries"]] == [1, 2, 3]
    assert read_api.get_signal_evaluation(db_url, "no-such-eval") is None

    rows = read_api.list_forward_returns(db_url, evaluation_id).items
    assert {row["status"] for row in rows} == {"OK", "NO_BAR"}
    for row in rows:
        if row["status"] == "OK":
            assert row["forward_return"] is not None
        else:
            assert row["forward_return"] is None  # never a fabricated zero
    only_ok = read_api.list_forward_returns(db_url, evaluation_id, status="OK").items
    assert only_ok and all(row["status"] == "OK" for row in only_ok)


def test_read_api_module_is_select_only() -> None:
    """The read layer must not contain a write statement (structural guard)."""
    import pathlib

    source = pathlib.Path(read_api.__file__).read_text(encoding="utf-8").upper()
    for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE", "DROP ", "ALTER "):
        assert forbidden not in source, f"read API contains {forbidden.strip()}"
