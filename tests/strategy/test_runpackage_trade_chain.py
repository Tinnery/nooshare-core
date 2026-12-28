"""self_check 交易链关联一致性校验测试。

针对 v0.4 新增的 6 条引用完整性规则，逐条构造破损 RunPackage dict，
验证 self_check 能准确检出。所有测试直接调用 self_check()，
不依赖引擎或数据库。
"""
from __future__ import annotations

import copy

from nooshare_core.strategy.contract.runpackage import SCHEMA_VERSION, self_check


def _base_package() -> dict:
    """构造一个合法的最小 RunPackage dict，self_check 应返回空列表。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "run_id": "run-001",
            "experiment_id": "exp-001",
            "variant_id": "var-001",
            "strategy_commit": "abc1234",
            "data_version": "v1",
        },
        "signals": [
            {"signal_id": "sig-1"},
            {"signal_id": "sig-2"},
        ],
        "backtest_result": {
            "metadata": {"run_id": "run-001"},
            "trades": [
                {"trade_id": "trade-1", "initial_signal_id": "sig-1"},
                {"trade_id": "trade-2", "initial_signal_id": "sig-2"},
            ],
            "exit_events": [
                {"exit_event_id": "ee-1", "trade_id": "trade-1"},
            ],
            "orders": [
                {
                    "order_id": "ord-1",
                    "side": "BUY",
                    "signal_id": "sig-1",
                    "trade_id": "trade-1",
                    "exit_event_id": "ee-1",
                },
                {
                    "order_id": "ord-2",
                    "side": "BUY",
                    "signal_id": "sig-2",
                    "trade_id": "",
                    "exit_event_id": "",
                },
            ],
            "fills": [
                {
                    "fill_id": "fill-1",
                    "date": 20240102,
                    "order_id": "ord-1",
                    "trade_id": "trade-1",
                    "exit_event_id": "ee-1",
                },
                {
                    "fill_id": "fill-2",
                    "date": 20240103,
                    "order_id": "ord-2",
                    "trade_id": "",
                    "exit_event_id": "",
                },
            ],
            "trade_fill_allocations": [
                {
                    "trade_id": "trade-1",
                    "fill_id": "fill-1",
                    "allocation_role": "ENTRY",
                    "allocated_qty": 100,
                },
            ],
        },
    }


def test_base_package_passes():
    """基准包应通过全部校验。"""
    pkg = _base_package()
    assert self_check(pkg) == []


# ── 1. Trade → Signal ──────────────────────────────────────────────


def test_trade_references_missing_signal():
    """trade 的 initial_signal_id 引用不存在的 signal 应报错。"""
    pkg = _base_package()
    pkg["backtest_result"]["trades"].append(
        {"trade_id": "trade-bad", "initial_signal_id": "sig-ghost"}
    )
    problems = self_check(pkg)
    assert any("trade trade-bad" in p and "signal sig-ghost" in p for p in problems)


def test_trade_empty_signal_id_ok():
    """没有 ENTRY allocation 的独立 Trade 不强制补造 Signal。"""
    pkg = _base_package()
    pkg["backtest_result"]["trades"].append(
        {"trade_id": "trade-no-sig", "initial_signal_id": ""}
    )
    problems = self_check(pkg)
    assert not any("trade-no-sig" in p for p in problems)


def test_trade_initial_signal_must_match_first_entry_order():
    """首笔 ENTRY Fill 的 BUY Order 有 Signal 时，Trade 必须精确复制该 Signal。"""
    pkg = _base_package()
    trade = pkg["backtest_result"]["trades"][0]
    trade["initial_signal_id"] = ""
    problems = self_check(pkg)
    assert any(
        "trade-1" in p and "最早 ENTRY Fill 的 BUY Order signal_id" in p
        for p in problems
    )

    # 指向另一个存在的 Signal 也不能蒙混过关。
    trade["initial_signal_id"] = "sig-2"
    problems = self_check(pkg)
    assert any(
        "trade-1" in p and "最早 ENTRY Fill 的 BUY Order signal_id" in p
        for p in problems
    )


# ── 2. ExitEvent → Trade ───────────────────────────────────────────


def test_exit_event_references_missing_trade():
    """exit_event 的 trade_id 引用不存在的 trade 应报错。"""
    pkg = _base_package()
    pkg["backtest_result"]["exit_events"].append(
        {"exit_event_id": "ee-bad", "trade_id": "trade-ghost"}
    )
    problems = self_check(pkg)
    assert any("exit_event ee-bad" in p and "trade trade-ghost" in p for p in problems)


def test_exit_event_in_run_references_missing_trade():
    """run.exit_events 中的 exit_event 引用不存在的 trade 也应报错。"""
    pkg = _base_package()
    pkg["run"]["exit_events"] = [
        {"exit_event_id": "ee-run-bad", "trade_id": "trade-phantom"}
    ]
    problems = self_check(pkg)
    assert any(
        "exit_event ee-run-bad" in p and "trade trade-phantom" in p
        for p in problems
    )


# ── 3. Order → Trade ───────────────────────────────────────────────


def test_order_references_missing_trade():
    """order 的 trade_id（非空）引用不存在的 trade 应报错。"""
    pkg = _base_package()
    pkg["backtest_result"]["orders"].append(
        {
            "order_id": "ord-bad",
            "signal_id": "sig-1",
            "trade_id": "trade-ghost",
            "exit_event_id": "",
        }
    )
    problems = self_check(pkg)
    assert any("order ord-bad" in p and "trade trade-ghost" in p for p in problems)


def test_order_empty_trade_id_ok():
    """BUY Order 在首笔 Fill 前允许 trade_id 为空。"""
    pkg = _base_package()
    problems = self_check(pkg)
    assert not any("ord-2" in p and "trade" in p for p in problems)


def test_sell_order_requires_trade_id():
    """普通调仓 SELL 和退出 SELL 均必须携带 Trade ID。"""
    pkg = _base_package()
    pkg["backtest_result"]["orders"].append(
        {
            "order_id": "ord-sell-missing-trade",
            "side": "SELL",
            "signal_id": "",
            "trade_id": "",
            "exit_event_id": "",
        }
    )
    problems = self_check(pkg)
    assert any(
        "ord-sell-missing-trade" in p and "缺少 trade_id" in p
        for p in problems
    )


# ── 4. Order → ExitEvent ───────────────────────────────────────────


def test_order_references_missing_exit_event():
    """order 的 exit_event_id（非空）引用不存在的 exit_event 应报错。"""
    pkg = _base_package()
    pkg["backtest_result"]["orders"].append(
        {
            "order_id": "ord-bad-ee",
            "signal_id": "sig-1",
            "trade_id": "trade-1",
            "exit_event_id": "ee-ghost",
        }
    )
    problems = self_check(pkg)
    assert any(
        "order ord-bad-ee" in p and "exit_event ee-ghost" in p for p in problems
    )


def test_order_empty_exit_event_id_ok():
    """order 的 exit_event_id 为空字符串时不报错。"""
    pkg = _base_package()
    # ord-2 already has exit_event_id="" in base package
    problems = self_check(pkg)
    assert not any("ord-2" in p and "exit_event" in p for p in problems)


# ── 5. Fill → Trade ────────────────────────────────────────────────


def test_fill_references_missing_trade():
    """fill 的 trade_id（非空）引用不存在的 trade 应报错。"""
    pkg = _base_package()
    pkg["backtest_result"]["fills"].append(
        {
            "fill_id": "fill-bad",
            "order_id": "ord-1",
            "trade_id": "trade-ghost",
            "exit_event_id": "",
        }
    )
    problems = self_check(pkg)
    assert any("fill fill-bad" in p and "trade trade-ghost" in p for p in problems)


def test_fill_empty_trade_id_ok():
    """fill 的 trade_id 为空字符串时不报错。"""
    pkg = _base_package()
    # fill-2 already has trade_id="" in base package
    problems = self_check(pkg)
    assert not any("fill-2" in p and "trade" in p for p in problems)


# ── 6. Fill → ExitEvent ────────────────────────────────────────────


def test_fill_references_missing_exit_event():
    """fill 的 exit_event_id（非空）引用不存在的 exit_event 应报错。"""
    pkg = _base_package()
    pkg["backtest_result"]["fills"].append(
        {
            "fill_id": "fill-bad-ee",
            "order_id": "ord-1",
            "trade_id": "trade-1",
            "exit_event_id": "ee-ghost",
        }
    )
    problems = self_check(pkg)
    assert any(
        "fill fill-bad-ee" in p and "exit_event ee-ghost" in p for p in problems
    )


def test_fill_empty_exit_event_id_ok():
    """fill 的 exit_event_id 为空字符串时不报错。"""
    pkg = _base_package()
    # fill-2 already has exit_event_id="" in base package
    problems = self_check(pkg)
    assert not any("fill-2" in p and "exit_event" in p for p in problems)


# ── 综合：多条破损同时检出 ──────────────────────────────────────────


def test_multiple_violations_all_detected():
    """同时注入多条破损，self_check 应全部检出。"""
    pkg = _base_package()
    # Trade → Signal 破损
    pkg["backtest_result"]["trades"].append(
        {"trade_id": "trade-bad1", "initial_signal_id": "sig-missing"}
    )
    # Order → Trade 破损
    pkg["backtest_result"]["orders"].append(
        {"order_id": "ord-bad1", "signal_id": "sig-1", "trade_id": "trade-missing", "exit_event_id": ""}
    )
    # Fill → ExitEvent 破损
    pkg["backtest_result"]["fills"].append(
        {"fill_id": "fill-bad1", "order_id": "ord-1", "trade_id": "trade-1", "exit_event_id": "ee-missing"}
    )
    problems = self_check(pkg)
    assert any("trade-bad1" in p and "sig-missing" in p for p in problems)
    assert any("ord-bad1" in p and "trade-missing" in p for p in problems)
    assert any("fill-bad1" in p and "ee-missing" in p for p in problems)
    # 至少 3 条问题
    assert len(problems) >= 3


def test_first_entry_signal_is_independent_of_allocation_array_order():
    """Earlier Fill date wins even when its allocation appears later in the list."""
    pkg = _base_package()
    pkg["backtest_result"]["orders"].append(
        {
            "order_id": "ord-1-late",
            "side": "BUY",
            "signal_id": "sig-2",
            "trade_id": "trade-1",
            "exit_event_id": "",
        }
    )
    pkg["backtest_result"]["fills"].append(
        {
            "fill_id": "fill-1-late",
            "date": 20240105,
            "order_id": "ord-1-late",
            "trade_id": "trade-1",
            "exit_event_id": "",
        }
    )
    pkg["backtest_result"]["trade_fill_allocations"].insert(
        0,
        {
            "trade_id": "trade-1",
            "fill_id": "fill-1-late",
            "allocation_role": "ENTRY",
            "allocated_qty": 100,
        },
    )

    problems = self_check(pkg)
    assert not any("trade trade-1 initial_signal_id" in p for p in problems)


def test_same_day_multiple_entry_fills_sorted_by_timestamp():
    """G2 minute-level data may have multiple ENTRY fills on the same date.
    self_check now uses timestamp ordering (not date uniqueness) to determine
    the initial signal, so same-day fills are accepted and sorted by timestamp."""
    pkg = _base_package()
    # Add a second BUY order on the same date with a different signal
    pkg["backtest_result"]["orders"].append(
        {
            "order_id": "ord-1-same-day",
            "side": "BUY",
            "signal_id": "sig-2",
            "trade_id": "trade-1",
            "exit_event_id": "",
        }
    )
    # Add a second fill on the same date but with a later timestamp
    pkg["backtest_result"]["fills"].append(
        {
            "fill_id": "fill-1-same-day",
            "date": 20240102,
            "timestamp": "2024-01-02T10:30:00",
            "order_id": "ord-1-same-day",
            "trade_id": "trade-1",
            "exit_event_id": "",
        }
    )
    pkg["backtest_result"]["trade_fill_allocations"].append(
        {
            "trade_id": "trade-1",
            "fill_id": "fill-1-same-day",
            "allocation_role": "ENTRY",
            "allocated_qty": 100,
        }
    )

    problems = self_check(pkg)
    # The old rejection is gone; same-day fills are now sorted by timestamp
    assert not any(
        "trade trade-1" in p and "多个 ENTRY Fill" in p
        for p in problems
    )
