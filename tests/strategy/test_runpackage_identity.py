"""RunPackage 身份门禁测试（Strategy Producer 端）。"""
import pytest
from nooshare_core.strategy.contract.runpackage import self_check


def test_duplicate_order_id_detected():
    """重复 order_id 必须被检测。"""
    package = {
        "schema_version": 1,
        "run": {"run_id": "test-run-1"},
        "signals": [{"signal_id": "sig-1"}],
        "backtest_result": {
            "metadata": {"run_id": "test-run-1"},
            "orders": [
                {"order_id": "ord-1", "signal_id": "sig-1"},
                {"order_id": "ord-1", "signal_id": "sig-1"},  # duplicate
            ],
            "fills": [],
            "trades": [],
            "trade_fill_allocations": [],
            "exit_events": [],
        },
    }
    problems = self_check(package)
    assert any("DUPLICATE_ORDER_ID" in p for p in problems)


def test_duplicate_fill_id_detected():
    """重复 fill_id 必须被检测。"""
    package = {
        "schema_version": 1,
        "run": {"run_id": "test-run-2"},
        "signals": [{"signal_id": "sig-1"}],
        "backtest_result": {
            "metadata": {"run_id": "test-run-2"},
            "orders": [{"order_id": "ord-1", "signal_id": "sig-1"}],
            "fills": [
                {"fill_id": "fill-1", "order_id": "ord-1"},
                {"fill_id": "fill-1", "order_id": "ord-1"},  # duplicate
            ],
            "trades": [],
            "trade_fill_allocations": [],
            "exit_events": [],
        },
    }
    problems = self_check(package)
    assert any("DUPLICATE_FILL_ID" in p for p in problems)


def test_duplicate_trade_id_detected():
    """重复 trade_id 必须被检测。"""
    package = {
        "schema_version": 1,
        "run": {"run_id": "test-run-3"},
        "signals": [{"signal_id": "sig-1"}],
        "backtest_result": {
            "metadata": {"run_id": "test-run-3"},
            "orders": [{"order_id": "ord-1", "signal_id": "sig-1"}],
            "fills": [{"fill_id": "fill-1", "order_id": "ord-1"}],
            "trades": [
                {"trade_id": "trade-1", "initial_signal_id": "sig-1"},
                {"trade_id": "trade-1", "initial_signal_id": "sig-1"},  # duplicate
            ],
            "trade_fill_allocations": [],
            "exit_events": [],
        },
    }
    problems = self_check(package)
    assert any("DUPLICATE_TRADE_ID" in p for p in problems)


def test_dangling_fill_to_order():
    """Fill 引用不存在的 Order 必须被检测。"""
    package = {
        "schema_version": 1,
        "run": {"run_id": "test-run-4"},
        "signals": [{"signal_id": "sig-1"}],
        "backtest_result": {
            "metadata": {"run_id": "test-run-4"},
            "orders": [{"order_id": "ord-1", "signal_id": "sig-1"}],
            "fills": [{"fill_id": "fill-1", "order_id": "ord-nonexistent"}],
            "trades": [],
            "trade_fill_allocations": [],
            "exit_events": [],
        },
    }
    problems = self_check(package)
    assert any("ord-nonexistent" in p for p in problems)


def test_dangling_order_to_signal():
    """Order 引用不存在的 Signal 必须被检测。"""
    package = {
        "schema_version": 1,
        "run": {"run_id": "test-run-5"},
        "signals": [{"signal_id": "sig-1"}],
        "backtest_result": {
            "metadata": {"run_id": "test-run-5"},
            "orders": [{"order_id": "ord-1", "signal_id": "sig-nonexistent"}],
            "fills": [],
            "trades": [],
            "trade_fill_allocations": [],
            "exit_events": [],
        },
    }
    problems = self_check(package)
    assert any("sig-nonexistent" in p for p in problems)


def test_valid_124_t1_rejected_orders_pass():
    """124 个唯一 order_id 的 T+1 拒单必须通过。"""
    package = {
        "schema_version": 1,
        "run": {"run_id": "test-run-6"},
        "signals": [{"signal_id": "sig-1"}],
        "backtest_result": {
            "metadata": {"run_id": "test-run-6"},
            "orders": [
                {"order_id": f"ord-{i}", "signal_id": "sig-1", "status": "REJECTED"}
                for i in range(124)
            ],
            "fills": [],
            "trades": [],
            "trade_fill_allocations": [],
            "exit_events": [],
        },
    }
    problems = self_check(package)
    # Should pass (no duplicate IDs)
    assert not any("DUPLICATE" in p for p in problems)

def test_duplicate_signal_id_detected():
    """重复 signal_id 必须被检测（v0.7 补齐）。"""
    package = {
        'schema_version': 1,
        'run': {'run_id': 'test-run-sig'},
        'signals': [
            {'signal_id': 'sig-dup'},
            {'signal_id': 'sig-dup'},  # duplicate
        ],
        'backtest_result': {
            'metadata': {'run_id': 'test-run-sig'},
            'orders': [],
            'fills': [],
            'trades': [],
            'trade_fill_allocations': [],
            'exit_events': [],
        },
    }
    problems = self_check(package)
    assert any('DUPLICATE_SIGNAL_ID' in p for p in problems)


def test_duplicate_exit_event_id_detected():
    """重复 exit_event_id 必须被检测（v0.7 补齐）。"""
    package = {
        'schema_version': 1,
        'run': {
            'run_id': 'test-run-ee',
            'exit_events': [
                {'exit_event_id': 'ee-dup', 'trade_id': 't-1'},
                {'exit_event_id': 'ee-dup', 'trade_id': 't-1'},  # duplicate
            ],
        },
        'signals': [{'signal_id': 'sig-1'}],
        'backtest_result': {
            'metadata': {'run_id': 'test-run-ee'},
            'orders': [],
            'fills': [],
            'trades': [{'trade_id': 't-1', 'initial_signal_id': 'sig-1'}],
            'trade_fill_allocations': [],
            'exit_events': [],
        },
    }
    problems = self_check(package)
    assert any('DUPLICATE_EXIT_EVENT_ID' in p for p in problems)
