"""Persistence integration: the canonical event chain lands in PostgreSQL, once.

Runs against a real PostgreSQL database (DEV by default) and is skipped when the
database or the revision-0008 fact tables are unavailable — a skip is reported
as a skip, never as a pass.

What this proves end to end:
  - publish_run writes identity + manifest + every fact table atomically;
  - the stored rows reconcile: cash from the ledger, equity from snapshots;
  - independent validation outcomes are stored and all PASS;
  - re-publishing identical content is a no-op duplicate;
  - re-publishing different content under the same run id is rejected;
  - the database itself refuses to overwrite a published run.

Test rows use clearly identifiable ids and are deleted in teardown; no existing
research data is touched.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from psycopg.types.json import Jsonb

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.historical_runtime import read_api
from nooshare_core.backtest.historical_runtime.db_fact_digest import (
    NOT_VERIFIABLE,
    verify_db_fact_digest,
)
from nooshare_core.backtest.historical_runtime.execution_facts import publish_run
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.pg import RunConflictError
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.historical_runtime.validation import PASS, validate_result
from tests.backtest.builders.b0_market_inputs import B0_END, B0_START, build_dual_series_fixture
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

# The DSN comes from the shared gate (explicit env only, shared databases
# refused); nothing in this module connects at import time any more.
from tests.backtest.integration.conftest import DB_URL

# Only deliberate fact-tampering tests use the disposable CI database owner's
# connection to bypass immutable-row triggers. The simulation/persistence path
# and all digest verification continue to use the ordinary non-superuser DB_URL.
_TAMPER_DB_URL = os.environ.get("BACKTEST_TEST_ADMIN_DATABASE_URL") or DB_URL


def _tamper_connection():
    return psycopg.connect(_TAMPER_DB_URL)


SRUN = "srun-persistence-it"
INITIAL_CASH = Decimal("100000")
JAN02 = date(2024, 1, 2)
JAN05 = date(2024, 1, 5)
ZERO_COSTS = CostModel(0.0, 0.0, 0.0, 0.0)
LISTING = str(uuid.uuid5(uuid.NAMESPACE_URL, "persistence-it-listing"))

FACT_TABLES = (
    "order_event",
    "fill_event",
    "trade_lifecycle",
    "trade_fill_allocation",
    "exit_event",
    "cash_ledger",
    "position_snapshot",
    "equity_point",
    "execution_deviation",
    "validation_result",
)


_REQUIRE_DB = os.environ.get("BACKTEST_REQUIRE_DB") == "1"


@pytest.fixture(autouse=True)
def _require_database(require_database: str):
    """Every test here needs the disposable database the shared gate resolved.

    The gate refuses shared databases outright and, under
    ``BACKTEST_REQUIRE_DB=1``, fails instead of skipping when the database or
    its schema is missing — so a green job never means "silently skipped".
    """
    assert require_database == DB_URL


def _build_run(run_id: str, initial_cash: Decimal = INITIAL_CASH):
    """One canonical run on the sealed Raw/HFQ fixture, keyed by a UUID listing."""
    dual = build_dual_series_fixture()
    raw = tuple(replace(b, listing_id=LISTING) for b in dual.raw_bars)
    hfq = tuple(replace(b, listing_id=LISTING) for b in dual.hfq_bars)
    runner = FixtureCanonicalPortfolioRunner(
        clock=dual.clock_for(hfq, "market.daily_bar_hfq"),
        universe=Universe.of([LISTING]),
        initial_cash=initial_cash,
        backtest_run_id=run_id,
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
            Signal(SRUN, LISTING, JAN02, SignalAction.ENTRY),
            Signal(SRUN, LISTING, JAN05, SignalAction.EXIT),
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
    return runner, manifest, checks


def _build_rejected_run(run_id: str):
    """One main-board order at the +10% open: rejected, persisted as a deviation."""
    dual = build_dual_series_fixture()
    raw = tuple(replace(b, listing_id=LISTING) for b in dual.raw_bars)
    hfq = tuple(replace(b, listing_id=LISTING) for b in dual.hfq_bars)
    runner = FixtureCanonicalPortfolioRunner(
        clock=dual.clock_for(hfq, "market.daily_bar_hfq"),
        universe=Universe.of([LISTING]),
        initial_cash=INITIAL_CASH,
        backtest_run_id=run_id,
        config=KernelExecutionConfig(
            allocation=FixedSharesAllocation(100),
            cost_model=ZERO_COSTS,
            listing_identities={
                LISTING: ListingIdentity(LISTING, exchange="sh", symbol_code="600001")
            },
        ),
        raw_execution_clock=dual.clock_for(raw, "market.daily_bar"),
    )
    dataset = SignalDataset.of(
        [Signal(SRUN, LISTING, JAN02, SignalAction.ENTRY)],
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
    return runner, manifest, checks


def _cleanup(*run_ids: str) -> None:
    with psycopg.connect(DB_URL) as conn:
        for run_id in run_ids:
            conn.execute(
                "DELETE FROM backtest.backtest_run WHERE backtest_run_id = %s", (run_id,)
            )
        conn.commit()


@pytest.fixture
def published_run():
    run_id = f"bt-persist-it-{uuid.uuid4().hex[:10]}"
    runner, manifest, checks = _build_run(run_id)
    publication, counts = publish_run(
        DB_URL, runner.build_backtest_run(manifest), manifest, runner.result, checks
    )
    try:
        yield run_id, runner, manifest, publication, counts
    finally:
        _cleanup(run_id)


def test_full_event_chain_is_persisted(published_run) -> None:
    run_id, runner, manifest, publication, counts = published_run
    assert publication.outcome == "published"
    result = runner.result

    with psycopg.connect(DB_URL) as conn:
        stored = {
            table: conn.execute(
                f"SELECT count(*) FROM backtest.{table} WHERE backtest_run_id = %s",  # noqa: S608
                (run_id,),
            ).fetchone()[0]
            for table in FACT_TABLES
        }

    assert stored["order_event"] == counts.orders == len(result.orders) == 2
    assert stored["fill_event"] == counts.fills == len(result.fills) == 2
    assert stored["trade_lifecycle"] == counts.trades == 1
    assert stored["trade_fill_allocation"] == counts.allocations == 2
    assert stored["exit_event"] == counts.exit_events == 1
    assert stored["cash_ledger"] == counts.ledger_entries == len(result.ledger)
    assert stored["position_snapshot"] == counts.position_snapshots > 0
    assert stored["equity_point"] == counts.equity_points == 5  # five official days
    assert stored["validation_result"] == counts.validations == 9


def _fact_items(run_id: str, fact: str) -> list[dict]:
    page = read_api.list_execution_facts(DB_URL, run_id, fact, limit=1000)
    assert page.returned == len(page.items)
    return list(page.items)


def _date_from_int(value: int) -> date:
    return date(value // 10000, value // 100 % 100, value % 100)


def test_public_read_api_reconstructs_every_persisted_fact(published_run) -> None:
    """A fresh DB connection must recover every event family field by field.

    Counts are not enough: an implementation could persist the right number of
    rows with wrong prices, associations or balances. This test compares the
    stored rows against the canonical result that produced them.
    """
    run_id, runner, manifest, _, _ = published_run
    result = runner.result
    assert result is not None

    orders = {row["order_id"]: row for row in _fact_items(run_id, "orders")}
    assert len(orders) == len(result.orders)
    for order in result.orders:
        row = orders[order.order_id]
        assert str(row["listing_id"]) == order.symbol
        assert row["side"] == order.side
        assert row["status"] == order.status
        assert row["reason"] == order.reason
        assert row["requested_shares"] == order.requested_shares
        assert row["filled_shares"] == order.filled_shares
        assert row["decision_date"] == _date_from_int(order.decision_date).isoformat()
        assert row["execution_date"] == _date_from_int(order.date).isoformat()
        assert row["signal_id"] == order.signal_id
        assert row["trade_id"] == order.trade_id
        assert row["exit_event_id"] == order.exit_event_id
        assert row["trigger_type"] == order.trigger_type
        assert D(row["trigger_price"]) == D(order.trigger_price)
        assert D(row["target_weight"]) == D(order.target_weight)

    fills = {row["fill_id"]: row for row in _fact_items(run_id, "fills")}
    assert len(fills) == len(result.fills)
    for fill in result.fills:
        row = fills[fill.fill_id]
        assert row["order_id"] == fill.order_id
        assert str(row["listing_id"]) == fill.symbol
        assert row["side"] == fill.side
        assert row["shares"] == fill.shares
        assert D(row["price"]) == D(fill.price)
        assert D(row["commission"]) == D(fill.commission)
        assert D(row["stamp_duty"]) == D(fill.stamp_duty)
        assert D(row["transfer_fee"]) == D(fill.transfer_fee)
        assert D(row["slippage"]) == D(fill.slippage)
        assert D(row["net_cash"]) == D(fill.net_cash)
        assert row["trade_date"] == _date_from_int(fill.date).isoformat()
        assert row["trade_id"] == fill.trade_id
        assert row["exit_event_id"] == fill.exit_event_id

    trades = {row["trade_id"]: row for row in _fact_items(run_id, "trades")}
    assert len(trades) == len(result.trades)
    for trade in result.trades:
        row = trades[trade.trade_id]
        assert row["status"] == trade.status
        assert row["entry_qty"] == trade.entry_qty
        assert row["exit_qty"] == trade.exit_qty
        assert row["open_qty"] == trade.open_qty
        assert D(row["avg_entry_price"]) == D(trade.avg_entry_price)
        assert D(row["avg_exit_price"]) == D(trade.avg_exit_price)
        assert D(row["gross_pnl"]) == D(trade.gross_pnl)
        assert D(row["net_pnl"]) == D(trade.net_pnl)
        assert D(row["total_cost"]) == D(trade.total_cost)
        assert row["holding_days"] == trade.holding_days
        assert row["exit_reason"] == trade.exit_reason

    allocations = {
        (row["trade_id"], row["fill_id"], row["allocation_role"], row["allocated_qty"])
        for row in _fact_items(run_id, "allocations")
    }
    assert allocations == {
        (a.trade_id, a.fill_id, a.allocation_role, a.allocated_qty)
        for a in result.trade_fill_allocations
    }

    exit_events = {row["exit_event_id"]: row for row in _fact_items(run_id, "exit_events")}
    assert len(exit_events) == len(result.exit_events)
    for event in result.exit_events:
        row = exit_events[event.exit_event_id]
        assert row["trade_id"] == event.trade_id
        assert row["reason"] == event.reason
        assert row["status"] == event.status
        assert row["trigger_type"] == event.trigger_type
        assert D(row["reference_price"]) == D(event.reference_price)
        assert D(row["stop_price"]) == D(event.stop_price)
        assert D(row["take_price"]) == D(event.take_price)

    ledger = _fact_items(run_id, "cash_ledger")
    assert len(ledger) == len(result.ledger)
    for seq, (row, entry) in enumerate(zip(ledger, result.ledger, strict=True)):
        assert row["seq"] == seq
        assert row["kind"] == entry.kind
        assert (str(row["listing_id"]) if row["listing_id"] else "") == entry.symbol
        assert row["shares"] == entry.shares
        assert D(row["cash_delta"]) == D(entry.cash_delta)
        assert row["note"] == entry.note
    assert D(ledger[-1]["balance_after"]) == D(manifest.final_cash)

    positions = _fact_items(run_id, "positions")
    assert len(positions) == len(result.positions)
    for row, snapshot in zip(positions, result.positions, strict=True):
        assert row["trade_date"] == _date_from_int(snapshot.date).isoformat()
        assert str(row["listing_id"]) == snapshot.symbol
        assert row["shares"] == snapshot.shares
        assert D(row["avg_cost"]) == D(snapshot.avg_cost)
        assert D(row["last_price"]) == D(snapshot.last_price)
        assert D(row["market_value"]) == D(snapshot.market_value)
        assert row["price_stale"] == snapshot.price_stale

    equity = _fact_items(run_id, "equity")
    assert len(equity) == len(result.equity_curve)
    for row, point in zip(equity, result.equity_curve, strict=True):
        assert row["trade_date"] == _date_from_int(point.date).isoformat()
        assert D(row["cash"]) == D(point.cash)
        assert D(row["market_value"]) == D(point.market_value)
        assert D(row["total_asset"]) == D(point.total_asset)
        assert D(row["nav"]) == D(point.nav)
        assert D(row["cumulative_return"]) == D(point.cumulative_return)

    validations = _fact_items(run_id, "validations")
    assert {row["status"] for row in validations} == {PASS}


def test_stored_rows_reconcile_against_the_stored_summary(published_run) -> None:
    """Recompute cash and equity from the persisted rows, not from the manifest."""
    run_id, runner, manifest, _, _ = published_run
    with psycopg.connect(DB_URL) as conn:
        initial, final_cash, final_equity = conn.execute(
            "SELECT initial_cash, final_cash, final_equity FROM backtest.backtest_run "
            "WHERE backtest_run_id = %s",
            (run_id,),
        ).fetchone()
        ledger_sum = conn.execute(
            "SELECT COALESCE(SUM(cash_delta), 0) FROM backtest.cash_ledger "
            "WHERE backtest_run_id = %s AND kind IN ('BUY', 'SELL')",
            (run_id,),
        ).fetchone()[0]
        last_day, last_cash, last_total = conn.execute(
            "SELECT trade_date, cash, total_asset FROM backtest.equity_point "
            "WHERE backtest_run_id = %s ORDER BY trade_date DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        market_value = conn.execute(
            "SELECT COALESCE(SUM(market_value), 0) FROM backtest.position_snapshot "
            "WHERE backtest_run_id = %s AND trade_date = %s",
            (run_id, last_day),
        ).fetchone()[0]
        engine, semantics = conn.execute(
            "SELECT execution_engine, execution_semantics FROM backtest.run_manifest "
            "WHERE backtest_run_id = %s",
            (run_id,),
        ).fetchone()

    assert Decimal(initial) + Decimal(ledger_sum) == Decimal(final_cash)
    assert Decimal(last_cash) + Decimal(market_value) == Decimal(last_total)
    assert Decimal(last_total) == Decimal(final_equity)
    assert Decimal(final_cash) == manifest.final_cash == Decimal("100300.000000")
    assert engine.startswith("canonical-kernel-v")
    assert semantics["allocation_policy"] == "fixed_shares"
    assert semantics["price_convention"] == "hfq_research_raw_execution_raw_mark"


@pytest.fixture
def rejected_run():
    run_id = f"bt-reject-it-{uuid.uuid4().hex[:10]}"
    runner, manifest, checks = _build_rejected_run(run_id)
    publication, counts = publish_run(
        DB_URL, runner.build_backtest_run(manifest), manifest, runner.result, checks
    )
    try:
        yield run_id, runner, manifest, publication, counts
    finally:
        _cleanup(run_id)


def test_a_rejected_order_is_persisted_as_a_deviation(rejected_run) -> None:
    run_id, runner, _, publication, counts = rejected_run
    assert publication.outcome == "published"
    result = runner.result
    assert result is not None and len(result.deviations) == 1
    assert result.fills == []
    assert counts.deviations == 1

    rows = _fact_items(run_id, "deviations")
    assert len(rows) == 1
    row = rows[0]
    deviation = result.deviations[0]
    assert str(row["listing_id"]) == deviation.symbol
    assert D(row["target_weight"]) == D(deviation.target_weight)
    assert row["target_shares"] == deviation.target_shares
    assert row["filled_shares"] == deviation.filled_shares
    assert row["reason"] == deviation.reason == "OPEN_LIMIT_UP"


def test_validation_outcomes_are_stored_and_pass(published_run) -> None:
    run_id, _, _, _, counts = published_run
    with psycopg.connect(DB_URL) as conn:
        rows = conn.execute(
            "SELECT check_id, status FROM backtest.validation_result "
            "WHERE backtest_run_id = %s ORDER BY check_id",
            (run_id,),
        ).fetchall()
    assert len(rows) == counts.validations
    assert {status for _, status in rows} == {PASS}


def test_republishing_identical_content_is_a_noop_duplicate(published_run) -> None:
    run_id, runner, manifest, _, _ = published_run
    checks = validate_result(
        runner.result,
        initial_cash=manifest.initial_cash,
        final_cash=manifest.final_cash,
        final_equity=manifest.final_equity,
    )
    again, counts = publish_run(
        DB_URL, runner.build_backtest_run(manifest), manifest, runner.result, checks
    )
    assert again.outcome == "duplicate"
    assert counts.orders == 0  # nothing was written a second time

    with psycopg.connect(DB_URL) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM backtest.fill_event WHERE backtest_run_id = %s",
                (run_id,),
            ).fetchone()[0]
            == 2
        )


def test_conflicting_content_under_the_same_run_id_is_rejected(published_run) -> None:
    run_id, runner, manifest, _, _ = published_run
    conflicting = replace(manifest, initial_cash=Decimal("200000"))
    with pytest.raises(RunConflictError, match="immutable"):
        publish_run(DB_URL, runner.build_backtest_run(conflicting), conflicting)

    with psycopg.connect(DB_URL) as conn:
        stored = conn.execute(
            "SELECT initial_cash FROM backtest.backtest_run WHERE backtest_run_id = %s",
            (run_id,),
        ).fetchone()[0]
    assert Decimal(stored) == INITIAL_CASH  # original untouched


def test_database_refuses_to_overwrite_a_published_run(published_run) -> None:
    run_id, _, _, _, _ = published_run
    with psycopg.connect(DB_URL) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.backtest_run SET final_cash = 1 WHERE backtest_run_id = %s",
                (run_id,),
            )
        conn.rollback()
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.fill_event SET shares = 1 WHERE backtest_run_id = %s",
                (run_id,),
            )
        conn.rollback()


def test_overfill_is_rejected_by_the_database(published_run) -> None:
    run_id, _, _, _, _ = published_run
    with psycopg.connect(DB_URL) as conn:
        order_id = conn.execute(
            "SELECT order_id FROM backtest.order_event WHERE backtest_run_id = %s "
            "ORDER BY execution_date LIMIT 1",
            (run_id,),
        ).fetchone()[0]
        with pytest.raises(psycopg.errors.RaiseException, match="overfill"):
            conn.execute(
                """
                INSERT INTO backtest.fill_event (
                    fill_id, order_id, backtest_run_id, listing_id, side, shares,
                    price, net_cash, trade_date
                ) VALUES ('attack-fill', %s, %s, %s, 'BUY', 100000, 11, -1, '2024-01-03')
                """,
                (order_id, run_id, uuid.UUID(LISTING)),
            )
        conn.rollback()


def test_an_event_change_under_the_same_manifest_is_a_conflict(published_run) -> None:
    """The digest must cover events, not only the manifest summary."""
    _, runner, manifest, _, _ = published_run
    result = runner.result
    assert result is not None and result.fills and result.ledger
    checks = validate_result(
        result,
        initial_cash=manifest.initial_cash,
        final_cash=manifest.final_cash,
        final_equity=manifest.final_equity,
    )

    changed_fill = replace(result.fills[0], price=result.fills[0].price + Decimal("1"))
    result_with_changed_fill = replace(
        result, fills=[changed_fill, *result.fills[1:]]
    )
    with pytest.raises(RunConflictError, match="immutable"):
        publish_run(
            DB_URL,
            runner.build_backtest_run(manifest),
            manifest,
            result_with_changed_fill,
            checks,
        )

    changed_ledger = replace(
        result.ledger[0], cash_delta=result.ledger[0].cash_delta + Decimal("1")
    )
    result_with_changed_ledger = replace(
        result, ledger=[changed_ledger, *result.ledger[1:]]
    )
    with pytest.raises(RunConflictError, match="immutable"):
        publish_run(
            DB_URL,
            runner.build_backtest_run(manifest),
            manifest,
            result_with_changed_ledger,
            checks,
        )


def test_numeric_and_jsonb_boundaries_keep_decimal(published_run) -> None:
    """G7.4: NUMERIC reads back as Decimal; JSONB money is a string, not float."""
    run_id, _, manifest, _, _ = published_run
    with psycopg.connect(DB_URL) as conn:
        fill = conn.execute(
            "SELECT price, commission, net_cash FROM backtest.fill_event "
            "WHERE backtest_run_id = %s ORDER BY fill_seq LIMIT 1",
            (run_id,),
        ).fetchone()
        equity = conn.execute(
            "SELECT cash, market_value, total_asset, nav FROM backtest.equity_point "
            "WHERE backtest_run_id = %s ORDER BY point_seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        ledger = conn.execute(
            "SELECT cash_delta, balance_after FROM backtest.cash_ledger "
            "WHERE backtest_run_id = %s ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        stored_manifest, semantics = conn.execute(
            "SELECT manifest, execution_semantics FROM backtest.run_manifest "
            "WHERE backtest_run_id = %s",
            (run_id,),
        ).fetchone()

    assert all(isinstance(value, Decimal) for value in fill)
    assert all(isinstance(value, Decimal) for value in equity)
    assert all(isinstance(value, Decimal) for value in ledger)
    assert isinstance(stored_manifest["initial_cash"], str)
    assert isinstance(stored_manifest["final_cash"], str)
    assert isinstance(stored_manifest["final_equity"], str)
    assert stored_manifest["initial_cash"] == str(manifest.initial_cash)
    assert stored_manifest["final_cash"] == str(manifest.final_cash)
    assert stored_manifest["final_equity"] == str(manifest.final_equity)
    # Cost basis points are configuration ratios, not money; they may be JSON
    # numbers. No monetary value in the semantics block is a JSON number.
    assert isinstance(semantics["costs"]["commission_bp"], float)
    assert isinstance(stored_manifest["final_positions"], dict)


def test_db_fact_digest_passes_and_is_stable(published_run) -> None:
    run_id, _, _, _, _ = published_run
    first = verify_db_fact_digest(DB_URL, run_id)
    second = verify_db_fact_digest(DB_URL, run_id)
    assert first.passed is True, first.reason
    assert second.passed is True
    assert first.expected == second.expected == first.actual


def test_db_fact_digest_detects_a_changed_fill(published_run) -> None:
    run_id, _, _, _, _ = published_run
    with _tamper_connection() as conn:
        conn.execute("SET session_replication_role = replica")
        original = conn.execute(
            "SELECT price FROM backtest.fill_event WHERE backtest_run_id = %s "
            "ORDER BY fill_seq LIMIT 1",
            (run_id,),
        ).fetchone()[0]
        conn.execute(
            "UPDATE backtest.fill_event SET price = price + 1 "
            "WHERE fill_id = (SELECT fill_id FROM backtest.fill_event "
            "WHERE backtest_run_id = %s ORDER BY fill_seq LIMIT 1)",
            (run_id,),
        )
        conn.execute("SET session_replication_role = origin")
        conn.commit()
    try:
        report = verify_db_fact_digest(DB_URL, run_id)
        assert report.status == "FAIL"
        assert report.actual != report.expected
    finally:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "UPDATE backtest.fill_event SET price = %s "
                "WHERE fill_id = (SELECT fill_id FROM backtest.fill_event "
                "WHERE backtest_run_id = %s ORDER BY fill_seq LIMIT 1)",
                (original, run_id),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()
    assert verify_db_fact_digest(DB_URL, run_id).passed is True


def test_db_fact_digest_detects_a_changed_ledger(published_run) -> None:
    run_id, _, _, _, _ = published_run
    with _tamper_connection() as conn:
        conn.execute("SET session_replication_role = replica")
        original = conn.execute(
            "SELECT cash_delta FROM backtest.cash_ledger "
            "WHERE backtest_run_id = %s ORDER BY seq LIMIT 1",
            (run_id,),
        ).fetchone()[0]
        conn.execute(
            "UPDATE backtest.cash_ledger SET cash_delta = cash_delta + 1 "
            "WHERE seq = (SELECT seq FROM backtest.cash_ledger "
            "WHERE backtest_run_id = %s ORDER BY seq LIMIT 1)",
            (run_id,),
        )
        conn.execute("SET session_replication_role = origin")
        conn.commit()
    try:
        assert verify_db_fact_digest(DB_URL, run_id).status == "FAIL"
    finally:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "UPDATE backtest.cash_ledger SET cash_delta = %s "
                "WHERE seq = (SELECT seq FROM backtest.cash_ledger "
                "WHERE backtest_run_id = %s ORDER BY seq LIMIT 1)",
                (original, run_id),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()
    assert verify_db_fact_digest(DB_URL, run_id).passed is True


def test_db_fact_digest_is_not_verifiable_without_a_manifest_digest(
    published_run,
) -> None:
    run_id, _, _, _, _ = published_run
    with _tamper_connection() as conn:
        conn.execute("SET session_replication_role = replica")
        original = conn.execute(
            "SELECT manifest FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (run_id,),
        ).fetchone()[0]
        conn.execute(
            "UPDATE backtest.run_manifest "
            "SET manifest = manifest - 'db_fact_digest' "
            "- 'db_fact_digest_version' WHERE backtest_run_id = %s",
            (run_id,),
        )
        conn.execute("SET session_replication_role = origin")
        conn.commit()
    try:
        report = verify_db_fact_digest(DB_URL, run_id)
        assert report.status == NOT_VERIFIABLE
    finally:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "UPDATE backtest.run_manifest SET manifest = %s "
                "WHERE backtest_run_id = %s",
                (Jsonb(original), run_id),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()


def _publish_temporary_run() -> str:
    run_id = f"bt-digest-tamper-{uuid.uuid4().hex[:10]}"
    runner, manifest, checks = _build_run(run_id)
    publication, _ = publish_run(
        DB_URL, runner.build_backtest_run(manifest), manifest, runner.result, checks
    )
    assert publication.outcome == "published"
    return run_id


def test_db_fact_digest_detects_a_missing_event() -> None:
    run_id = _publish_temporary_run()
    try:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "DELETE FROM backtest.position_snapshot WHERE ctid = "
                "(SELECT ctid FROM backtest.position_snapshot "
                "WHERE backtest_run_id = %s LIMIT 1)",
                (run_id,),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()
        report = verify_db_fact_digest(DB_URL, run_id)
        assert report.status == "FAIL"
        assert report.actual != report.expected
    finally:
        _cleanup(run_id)


def test_db_fact_digest_detects_a_changed_association() -> None:
    run_id = _publish_temporary_run()
    try:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "UPDATE backtest.fill_event SET trade_id = 'tampered-trade' "
                "WHERE fill_id = (SELECT fill_id FROM backtest.fill_event "
                "WHERE backtest_run_id = %s ORDER BY fill_seq LIMIT 1)",
                (run_id,),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()
        report = verify_db_fact_digest(DB_URL, run_id)
        assert report.status == "FAIL"
    finally:
        _cleanup(run_id)


def test_db_fact_digest_detects_a_tampered_manifest_digest(published_run) -> None:
    run_id, _, _, _, _ = published_run
    with _tamper_connection() as conn:
        conn.execute("SET session_replication_role = replica")
        original = conn.execute(
            "SELECT manifest FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (run_id,),
        ).fetchone()[0]
        conn.execute(
            "UPDATE backtest.run_manifest "
            "SET manifest = jsonb_set(manifest, '{db_fact_digest}', to_jsonb(%s::text)) "
            "WHERE backtest_run_id = %s",
            ("0" * 64, run_id),
        )
        conn.execute("SET session_replication_role = origin")
        conn.commit()
    try:
        report = verify_db_fact_digest(DB_URL, run_id)
        assert report.status == "FAIL"
    finally:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "UPDATE backtest.run_manifest SET manifest = %s "
                "WHERE backtest_run_id = %s",
                (Jsonb(original), run_id),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()
    assert verify_db_fact_digest(DB_URL, run_id).passed is True


def test_db_fact_digest_detects_an_extra_event() -> None:
    run_id = _publish_temporary_run()
    try:
        with _tamper_connection() as conn:
            conn.execute("SET session_replication_role = replica")
            conn.execute(
                "INSERT INTO backtest.execution_deviation "
                "(backtest_run_id, seq, trade_date, listing_id, target_weight, "
                " target_shares, filled_shares, reason) "
                "SELECT backtest_run_id, 9999, start_date, listing_id, 0, 0, 0, 'TAMPER' "
                "FROM backtest.backtest_run WHERE backtest_run_id = %s",
                (run_id,),
            )
            conn.execute("SET session_replication_role = origin")
            conn.commit()
        assert verify_db_fact_digest(DB_URL, run_id).status == "FAIL"
    finally:
        _cleanup(run_id)
