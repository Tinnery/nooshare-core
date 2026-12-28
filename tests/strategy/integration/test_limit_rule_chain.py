"""Cross-repo acceptance for A-share tradability rules on the production path.

Everything here runs through the real chain — ``persist_strategy_run`` publishes
an immutable Signal Dataset, ``run_portfolio_backtest`` consumes it with
Preflight, ``build_kernel_bars`` resolves the price-limit band from
``market.listing_price_limit``, and the canonical kernel decides the fill — on a
disposable PostgreSQL built by the warehouse migration chain. No ``RuleSet``
unit call stands in for it, because the defect this suite guards (L1: the
portfolio path never read the PIT table) lived exactly in that gap.

Expected outcomes are hand-computed in ``ci_limit_fixtures``; a wrong band shows
up as a wrong order state, not as a plausible-looking fill.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import psycopg
import pytest
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.tasks.run_portfolio_backtest import (
    LimitPolicyError,
    run_portfolio_backtest,
)

from nooshare_core.strategy.infrastructure.lab_persistence import persist_strategy_run
from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    StrategyRunRecord,
    build_dataset_ref,
    validate_identity,
    validate_signals,
)
from tests.strategy.integration import ci_limit_fixtures as fx

INITIAL_CASH = Decimal("1000000")
ALLOCATION = "fixed-shares:1000"


@pytest.fixture(scope="module")
def limit_db(warehouse_db: str) -> str:
    with psycopg.connect(warehouse_db) as conn:
        fx.install(conn)
    return warehouse_db


def _publish(db_url: str, listing: uuid.UUID, actions: dict) -> str:
    """Publish an immutable dataset through the production writer."""
    run_id = f"srun-limit-{uuid.uuid4().hex[:10]}"
    universe = Universe.of([str(listing)])
    signals = [
        Signal(run_id, str(listing), day, action, None, "limit-rule-probe")
        for day, action in sorted(actions.items())
    ]
    record = StrategyRunRecord(
        strategy_run_id=run_id,
        plugin_id="limit-rule-probe",
        plugin_version="0.0.1",
        strategy_repo_commit_hash="a" * 40,
        plugin_artifact_sha256="b" * 64,
        contract_version="2",
        identity_verification="UNVERIFIED",  # no artifact: this suite tests execution, not identity
        params={"probe": True},
        param_schema_version="1",
        universe_listing_ids=universe.listing_ids,
        universe_content_hash=universe.content_hash(),
        start_date=fx.D0,
        end_date=fx.D3,
        started_at=datetime.now(UTC),
    )
    validate_identity(record)
    ordered = validate_signals(signals, record)
    persist_strategy_run(
        db_url, record=record, signals=ordered, dataset=build_dataset_ref(ordered, record)
    )
    return run_id


def _execute(db_url: str, srid: str, *, has_exit: bool, policy: str = "strict"):
    btrid = f"bt-limit-{uuid.uuid4().hex[:10]}"
    outcome = run_portfolio_backtest(
        db_url,
        srid,
        backtest_run_id=btrid,
        initial_cash=INITIAL_CASH,
        allocation=ALLOCATION,
        start_date=fx.D0,
        end_date=fx.D3,
        exit_policy="signal-exits" if has_exit else "hold-to-end",
        limit_rule_policy=policy,
    )
    with psycopg.connect(db_url) as conn:
        orders = conn.execute(
            "SELECT decision_date, execution_date, side, status, reason,"
            " requested_shares, filled_shares FROM backtest.order_event"
            " WHERE backtest_run_id = %s ORDER BY decision_date, execution_date, side",
            (btrid,),
        ).fetchall()
        fills = conn.execute(
            "SELECT trade_date, side, shares, price FROM backtest.fill_event"
            " WHERE backtest_run_id = %s ORDER BY trade_date, side",
            (btrid,),
        ).fetchall()
        deviations = conn.execute(
            "SELECT trade_date, target_shares, filled_shares, reason"
            " FROM backtest.execution_deviation WHERE backtest_run_id = %s ORDER BY seq",
            (btrid,),
        ).fetchall()
        cash = conn.execute(
            "SELECT initial_cash, final_cash FROM backtest.backtest_run"
            " WHERE backtest_run_id = %s",
            (btrid,),
        ).fetchone()
        semantics = conn.execute(
            "SELECT execution_semantics FROM backtest.run_manifest WHERE backtest_run_id = %s",
            (btrid,),
        ).fetchone()[0]
    return outcome, btrid, orders, fills, deviations, cash, semantics


@pytest.fixture(scope="module")
def datasets(limit_db: str) -> dict[str, str]:
    """One published dataset per scenario (E and F share theirs)."""
    return {
        "limit_up": _publish(limit_db, fx.LIMIT_UP_LISTING, {fx.D0: SignalAction.ENTRY}),
        "intraday": _publish(limit_db, fx.INTRADAY_LISTING, {fx.D0: SignalAction.ENTRY}),
        "limit_down": _publish(
            limit_db,
            fx.LIMIT_DOWN_LISTING,
            {fx.D0: SignalAction.ENTRY, fx.D1: SignalAction.EXIT},
        ),
        "ipo": _publish(limit_db, fx.IPO_LISTING, {fx.D0: SignalAction.ENTRY}),
        "no_pit": _publish(limit_db, fx.NO_PIT_LISTING, {fx.D0: SignalAction.ENTRY}),
    }


# --- A: one-price limit-up -------------------------------------------------


def test_a_one_price_limit_up_buy_is_refused_and_recorded(limit_db, datasets) -> None:
    """开盘即涨停（一字板）：不成交、不动现金、留下偏离记录。"""
    outcome, _, orders, fills, deviations, cash, semantics = _execute(
        limit_db, datasets["limit_up"], has_exit=False
    )

    assert outcome.publication == "published"
    assert outcome.validation_passed is True, outcome.failed_checks
    assert len(orders) == 1
    decision_date, execution_date, side, status, reason, requested, filled = orders[0]
    assert (decision_date, execution_date, side) == (fx.D0, fx.D1, "BUY")
    assert status == "REJECTED" and reason == "OPEN_LIMIT_UP"
    assert (requested, filled) == (1000, 0)
    assert fills == []
    assert Decimal(cash[1]) == Decimal(cash[0]) == INITIAL_CASH
    assert [(d[0], d[1], d[2], d[3]) for d in deviations] == [
        (fx.D1, 1000, 0, "OPEN_LIMIT_UP")
    ]
    assert semantics["limit_rules"]["source"] == "pit_table"


# --- B: opens below the limit, locks intraday ------------------------------


def test_b_intraday_lock_still_fills_at_the_open(limit_db, datasets) -> None:
    """开盘未涨停、盘中封板：按次日开盘价代理成交，这是已披露的口径而非漏判。"""
    _, _, orders, fills, deviations, _, semantics = _execute(
        limit_db, datasets["intraday"], has_exit=False
    )

    assert orders[0][3] == "FILLED"
    assert len(fills) == 1
    listing_day, side, shares, price = fills[0]
    assert (listing_day, side, shares) == (fx.D1, "BUY", 1000)
    assert Decimal(price) == fx.EXPECTED_FILL_B[3]  # 10.50 x 1.0005
    assert deviations == []
    assert semantics["limit_rules"]["check_point"] == "open"


# --- C: limit-down exit is refused, then retried ---------------------------


def test_c_limit_down_exit_is_refused_then_retried(limit_db, datasets) -> None:
    """跌停卖不出：意图不丢失，下一可执行日重试到平仓。"""
    outcome, _, orders, fills, deviations, _, _ = _execute(
        limit_db, datasets["limit_down"], has_exit=True
    )

    by_side = {(row[2], row[3]): row for row in orders}
    assert by_side[("BUY", "FILLED")][1] == fx.D1
    assert by_side[("SELL", "REJECTED")][1] == fx.D2
    assert by_side[("SELL", "REJECTED")][4] == "OPEN_LIMIT_DOWN"
    assert by_side[("SELL", "FILLED")][1] == fx.D3

    assert [(row[0], row[1], row[2]) for row in fills] == [
        (fx.D1, "BUY", 1000),
        (fx.D3, "SELL", 1000),
    ]
    assert [d[3] for d in deviations] == ["OPEN_LIMIT_DOWN"]
    assert outcome.counts.orders == 3 and outcome.counts.fills == 2


# --- D: IPO no-limit day (the L1 fix) --------------------------------------


def test_d_ipo_no_limit_day_is_tradable_at_plus_thirty_percent(limit_db, datasets) -> None:
    """创业板上市初期无涨跌幅限制：+30% 开盘也能买，因为 PIT 说当日不设带宽。

    修复前这一单会被板块推导的 20% 带宽判成 OPEN_LIMIT_UP 拒单。
    """
    _, _, orders, fills, _, _, semantics = _execute(
        limit_db, datasets["ipo"], has_exit=False
    )

    assert orders[0][3] == "FILLED", orders
    assert len(fills) == 1
    assert Decimal(fills[0][3]) == fx.EXPECTED_FILL_D[3]  # 13.00 x 1.0005

    limits = semantics["limit_rules"]
    assert limits["facts_source"] == "market.listing_price_limit"
    assert limits["source"] == "pit_table"
    # D0..D2 carry applies=false -> three no-limit security-days, from PIT
    assert limits["coverage"]["no_limit_security_days"] == 3
    assert limits["coverage"]["pit_table_security_days"] == 4
    # 带宽来自 PIT 事实，不是板块推导：derived 计数必须为 0
    assert limits["coverage"]["derived_security_days"] == 0


# --- E/F: no covering PIT interval -----------------------------------------


def test_e_missing_pit_rule_is_refused_under_strict(limit_db, datasets) -> None:
    """无覆盖区间 = UNKNOWN：严格策略下拒单，不用板块前缀猜一个带宽。"""
    _, _, orders, fills, deviations, cash, semantics = _execute(
        limit_db, datasets["no_pit"], has_exit=False, policy="strict"
    )

    assert orders[0][3] == "REJECTED"
    assert orders[0][4] == "LIMIT_RULE_MISSING"
    assert fills == []
    assert Decimal(cash[1]) == INITIAL_CASH
    assert [d[3] for d in deviations] == ["LIMIT_RULE_MISSING"]

    limits = semantics["limit_rules"]
    assert limits["policy"] == "strict"
    assert limits["source"] == "unavailable"
    assert limits["coverage"]["missing_rule_security_days"] == 4
    assert limits["coverage"]["pit_table_security_days"] == 0


def test_f_derived_band_requires_explicit_authorisation(limit_db, datasets) -> None:
    """同一个 Dataset，明确授权后才允许板块推导，且披露为 derived。"""
    _, btrid, orders, fills, _, _, semantics = _execute(
        limit_db, datasets["no_pit"], has_exit=False, policy="derived_authorized"
    )

    assert orders[0][3] == "FILLED"
    assert Decimal(fills[0][3]) == fx.EXPECTED_FILL_F[3]  # 10.20 x 1.0005
    limits = semantics["limit_rules"]
    assert limits["policy"] == "derived_authorized"
    assert limits["source"] == "derived"
    assert limits["coverage"]["derived_security_days"] == 4
    assert btrid  # a distinct run id from the strict run on the same dataset


def test_an_unknown_policy_is_refused_before_any_run(limit_db, datasets) -> None:
    with pytest.raises(LimitPolicyError, match="unknown limit_rule_policy"):
        run_portfolio_backtest(
            limit_db,
            datasets["no_pit"],
            backtest_run_id=f"bt-limit-{uuid.uuid4().hex[:10]}",
            initial_cash=INITIAL_CASH,
            allocation=ALLOCATION,
            start_date=fx.D0,
            end_date=fx.D3,
            exit_policy="hold-to-end",
            limit_rule_policy="guess",
        )


# --- disclosure ------------------------------------------------------------


def test_the_manifest_discloses_the_limit_rule_basis(limit_db, datasets) -> None:
    """披露字段必须齐全，且 ipo_no_limit_honored 不许在无场景时谎报 true。"""
    _, _, _, _, _, _, semantics = _execute(limit_db, datasets["limit_up"], has_exit=False)
    limits = semantics["limit_rules"]

    assert set(limits) == {
        "policy",
        "check_point",
        "facts_source",
        "source",
        "ipo_no_limit_honored",
        "coverage",
    }
    assert set(limits["coverage"]) == {
        "total_security_days",
        "pit_table_security_days",
        "derived_security_days",
        "missing_rule_security_days",
        "conflicting_rule_security_days",
        "unresolved_security_days",
        "reference_price_unknown_security_days",
        "no_limit_security_days",
        "ipo_window_security_days",
    }
    # A long-listed main-board stock: nothing to evaluate, so nothing is claimed.
    assert limits["ipo_no_limit_honored"] is None
    assert limits["coverage"]["total_security_days"] == 4
