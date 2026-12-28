"""RunPackage Producer 单元测试（合成 BacktestResult，无 DB 依赖）。"""
from __future__ import annotations

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.execution.engine import EngineConfig, run as engine_run
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio

from nooshare_core.strategy.contract.runpackage import SCHEMA_VERSION, build_run_package, self_check


def _bars() -> dict[int, dict[str, Bar]]:
    def bar(date, o, h, l, c, ret=None, pre_close=None):
        return Bar(date=date, symbol="sh600001", open=o, high=h, low=l, close=c,
                   volume=1_000_000.0, ret=ret, pre_close=pre_close,
                   canonical_id="600001", exchange="sh")
    # V0.7 P0-4: 执行日必须有 pre_close（涨跌停参考），否则订单被
    # LIMIT_REFERENCE_UNKNOWN 保守拒绝，构造数据无法产生成交。
    return {
        20240101: {"sh600001": bar(20240101, 10.0, 10.5, 9.8, 10.2, 0.0, pre_close=10.0)},
        20240102: {"sh600001": bar(20240102, 10.2, 10.6, 10.0, 10.4, 0.0196, pre_close=10.2)},
        20240103: {"sh600001": bar(20240103, 10.4, 10.5, 8.5, 8.8, -0.1538, pre_close=10.4)},
        20240104: {"sh600001": bar(20240104, 8.8, 9.0, 8.6, 8.9, 0.0114, pre_close=8.8)},
    }


def _targets() -> dict[int, TargetPortfolio]:
    return {
        20240101: TargetPortfolio(decision_date=20240101, weights={"sh600001": 0.95},
                                  signal_ids={"sh600001": "sig-1"}),
        20240103: TargetPortfolio(decision_date=20240103, weights={}),  # 清仓
    }


SIGNALS = [
    {"signal_id": "sig-1", "canonical_id": "600001", "exchange": "sh",
     "symbol": "sh600001", "signal_date": 20240101,
     "feature_values": {"zscore_rsi_20": 2.3}, "reason_codes": ["ZSCORE_CROSS_UP"]},
]


def test_build_run_package_full_chain():
    """完整事件链组装 + 自检通过 + 引用闭环。"""
    result = engine_run(_bars(), _targets(), EngineConfig(run_id="11111111-1111-5111-8111-111111111111"))
    pkg = build_run_package(
        run_id="11111111-1111-5111-8111-111111111111",
        result=result,
        signals=SIGNALS,
        strategy_commit="abc1234",
        data_version="market_daily_adjusted_bar@v1@20240101-20240104",
    )
    assert pkg["schema_version"] == SCHEMA_VERSION
    assert pkg["run"]["run_id"] == result.metadata.run_id
    assert pkg["run"]["strategy_commit"] == "abc1234"
    assert pkg["signals"][0]["signal_id"] == "sig-1"
    br = pkg["backtest_result"]
    # 引用闭环
    order_signal_ids = {o["signal_id"] for o in br["orders"] if o.get("signal_id")}
    assert order_signal_ids <= {"sig-1"}
    fill_order_ids = {f["order_id"] for f in br["fills"]}
    assert fill_order_ids <= {o["order_id"] for o in br["orders"]}
    alloc = br["trade_fill_allocations"]
    assert {a["fill_id"] for a in alloc} <= {f["fill_id"] for f in br["fills"]}
    assert {a["trade_id"] for a in alloc} <= {t["trade_id"] for t in br["trades"]}
    assert self_check(pkg) == []


def test_run_id_mismatch_rejected():
    """run_id 与 engine metadata 不一致必须拒绝。"""
    result = engine_run(_bars(), _targets(), EngineConfig(run_id="22222222-2222-5222-8222-222222222222"))
    with pytest.raises(ValueError, match="run_id 不一致"):
        build_run_package(
            run_id="33333333-3333-5333-8333-333333333333",
            result=result, signals=[],
        )


def test_broken_reference_detected():
    """引用破损（allocation 指向不存在的 fill）必须被自检拦截。"""
    result = engine_run(_bars(), _targets(), EngineConfig(run_id="44444444-4444-5444-8444-444444444444"))
    pkg = build_run_package(
        run_id=result.metadata.run_id, result=result, signals=SIGNALS,
    )
    pkg["backtest_result"]["trade_fill_allocations"].append(
        {"trade_id": pkg["backtest_result"]["trades"][0]["trade_id"],
         "fill_id": "no-such-fill", "allocation_role": "ENTRY", "allocated_qty": 1}
    )
    problems = self_check(pkg)
    assert any("no-such-fill" in p for p in problems)


def test_ohlcv_smuggling_rejected():
    """夹带 OHLCV 字段必须被自检拦截。"""
    result = engine_run(_bars(), _targets(), EngineConfig(run_id="55555555-5555-5555-8555-555555555555"))
    pkg = build_run_package(
        run_id=result.metadata.run_id, result=result, signals=SIGNALS,
    )
    pkg["bars"] = {"20240101": [{"close": 10.2}]}
    problems = self_check(pkg)
    assert any("bars" in p for p in problems)
