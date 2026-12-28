"""Task A: ExitEvent 与 Artifact 完整性验收测试。

验收点：
1. result_from_dict 完整还原 exit_events（含 trigger_type）。
2. output_payload/output_hash 纳入 exit_events 与 Order.trigger_type/trigger_price。
3. 四种 ExitEvent 状态（pending/partial/complete/abandoned）正确序列化与重放。
4. 旧 JSON 无 trigger_type 时默认使用 "gap"。
5. 篡改 trigger_type 后 output_hash 变化。
6. validate_result 新增三项 ExitEvent 校验（引用、状态、trigger_type）。
"""
from __future__ import annotations

import json

from nooshare_core.backtest.domain.models import (
    BacktestResult,
    CostSummary,
    ExitEvent,
    Order,
    RunMetadata,
    Trade,
    result_from_dict,
)
from nooshare_core.backtest.api.artifact import (
    output_hash,
    output_payload,
    serialize,
    deserialize,
    validate_result,
)


def _minimal_result(
    exit_events=None,
    orders=None,
    trades=None,
) -> BacktestResult:
    trade = Trade(
        trade_id="T1", symbol="600519", status="CLOSED",
        opened_date=20240102, closed_date=20240110,
        entry_qty=100, exit_qty=100, open_qty=0,
    )
    return BacktestResult(
        metadata=RunMetadata(
            run_id="run-a", engine_version="0.4.0",
            config={"initial_cash": 1_000_000.0},
        ),
        trades=trades or [trade],
        exit_events=exit_events or [],
        orders=orders or [],
        costs=CostSummary(),
    )


# ---------- 1. result_from_dict 完整还原 exit_events ----------

def test_result_from_dict_restores_exit_events():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="touch",
    )
    result = _minimal_result(exit_events=[ee])
    restored = result_from_dict(result.to_dict())
    assert len(restored.exit_events) == 1
    r = restored.exit_events[0]
    assert r.exit_event_id == "EE1"
    assert r.trade_id == "T1"
    assert r.trigger_type == "touch"
    assert r.status == "complete"
    assert r.stop_price == 9.5


# ---------- 2. output_hash 纳入 exit_events 和 Order.trigger ----------

def test_output_hash_includes_exit_events():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="gap",
    )
    r1 = _minimal_result(exit_events=[])
    r2 = _minimal_result(exit_events=[ee])
    assert output_hash(r1) != output_hash(r2), "exit_events 必须参与 output_hash"


def test_output_hash_includes_order_trigger_fields():
    o1 = Order(
        date=20240103, symbol="600519", side="SELL", requested_shares=100,
        target_weight=0.0, status="FILLED", filled_shares=100,
        order_id="O1", trade_id="T1", exit_event_id="EE1",
        trigger_type="gap", trigger_price=0.0,
    )
    o2 = Order(
        date=20240103, symbol="600519", side="SELL", requested_shares=100,
        target_weight=0.0, status="FILLED", filled_shares=100,
        order_id="O1", trade_id="T1", exit_event_id="EE1",
        trigger_type="touch", trigger_price=9.5,
    )
    r1 = _minimal_result(orders=[o1])
    r2 = _minimal_result(orders=[o2])
    assert output_hash(r1) != output_hash(r2), "Order.trigger_type/trigger_price 必须参与 output_hash"


# ---------- 3. 四种状态序列化与重放 ----------

def test_four_exit_statuses_roundtrip():
    statuses = ["pending", "partial", "complete", "abandoned"]
    events = [
        ExitEvent(
            exit_event_id=f"EE-{s}", trade_id="T1", decision_date=20240105,
            reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
            take_price=12.0, status=s, trigger_type="gap",
        )
        for s in statuses
    ]
    result = _minimal_result(exit_events=events)
    text = serialize(result)
    restored = deserialize(text)
    assert len(restored.exit_events) == 4
    assert [e.status for e in restored.exit_events] == statuses


# ---------- 4. 旧 JSON 兼容：无 trigger_type 默认 "gap" ----------

def test_legacy_json_defaults_to_gap():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="gap",
    )
    result = _minimal_result(exit_events=[ee])
    data = result.to_dict()
    # 模拟旧 JSON：删除 trigger_type 字段
    for e in data["exit_events"]:
        del e["trigger_type"]
    restored = result_from_dict(data)
    assert restored.exit_events[0].trigger_type == "gap"


# ---------- 5. 篡改 trigger_type 后哈希变化 ----------

def test_tampering_trigger_type_changes_hash():
    ee_gap = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="gap",
    )
    ee_touch = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="touch",
    )
    r1 = _minimal_result(exit_events=[ee_gap])
    r2 = _minimal_result(exit_events=[ee_touch])
    assert output_hash(r1) != output_hash(r2), "篡改 trigger_type 必须改变 output_hash"


# ---------- 6. validate_result 新增三项校验 ----------

def test_validate_rejects_orphan_exit_event():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="NONEXISTENT", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="gap",
    )
    result = _minimal_result(exit_events=[ee])
    report = validate_result(result)
    check = [c for c in report.checks if c.name == "exit_event_trade_reference"][0]
    assert not check.passed


def test_validate_rejects_invalid_exit_status():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="bogus", trigger_type="gap",
    )
    result = _minimal_result(exit_events=[ee])
    report = validate_result(result)
    check = [c for c in report.checks if c.name == "exit_event_status_valid"][0]
    assert not check.passed


def test_validate_rejects_invalid_trigger_type():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="bogus",
    )
    result = _minimal_result(exit_events=[ee])
    report = validate_result(result)
    check = [c for c in report.checks if c.name == "exit_event_trigger_valid"][0]
    assert not check.passed


def test_validate_passes_clean_exit_events():
    ee = ExitEvent(
        exit_event_id="EE1", trade_id="T1", decision_date=20240105,
        reason="STOP_LOSS", reference_price=10.0, stop_price=9.5,
        take_price=12.0, status="complete", trigger_type="touch",
    )
    result = _minimal_result(exit_events=[ee])
    report = validate_result(result)
    for name in (
        "exit_event_trade_reference",
        "exit_event_status_valid",
        "exit_event_trigger_valid",
    ):
        check = [c for c in report.checks if c.name == name][0]
        assert check.passed, f"{name} should pass on clean data"
