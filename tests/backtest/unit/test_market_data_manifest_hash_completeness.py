"""输入 Hash 完整性。

两个具体缺口（PR #8 Review Thread）：

* **B1** ``InMemoryMarketDataSource.get_manifest()`` 的 ``content_hash`` 只用了
  ``(event_id, symbol_id, trading_date)`` 三元组。行情数值（OHLCV）完全不参与
  Hash —— 同一批事件换了价格，``content_hash`` 不变，于是「同一份输入」的
  声明失去意义，重放/对比都失去依据。
* **B2** ``JsonlMarketDataSource._envelope_of()`` 构造 ``MarketEventEnvelope``
  时没有传 ``metadata``。而 ``_manifest_identity_tuple`` 已把 ``metadata``
  纳入 Hash —— 结果是 manifest Hash 含 metadata、事件对象却没有，执行侧的
  ``is_st`` / 涨跌停 / ``mark_price`` 等信息凭空消失。

修复原则：不另造一套 Hash，B1 直接复用同一文件里 P2-9 已实现的
``_manifest_identity_tuple``（完整 Event Input Hash）。
"""
from __future__ import annotations

import json

import pytest

from nooshare_core.backtest.market_data.marketdata import (
    DailyBarPayload,
    EventType,
    MarketEventEnvelope,
    Precision,
    Resolution,
    TimeBarPayload,
    envelope_for_daily_bar,
    envelope_for_time_bar,
)
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.sources import InMemoryMarketDataSource, JsonlMarketDataSource

TRADING_DATE = 20240102


def _daily_event(
    *,
    close: float = 10.1,
    open_px: float = 10.0,
    high: float = 10.2,
    low: float = 9.9,
    volume: float | None = 10_000.0,
    pre_close: float | None = 10.0,
    metadata: dict | None = None,
    event_id: str = "bar:20240102:600519",
) -> MarketEventEnvelope:
    """构造一条日线事件（payload 是真正的 ``DailyBarPayload``）。"""
    return envelope_for_daily_bar(
        event_id=event_id,
        symbol_id="600519",
        exchange="sh",
        trading_date=TRADING_DATE,
        payload=DailyBarPayload(
            open=open_px,
            high=high,
            low=low,
            close=close,
            volume=volume,
            pre_close=pre_close,
        ),
        source_id="hash-test",
        source_version="v1",
        metadata=metadata,
    )


def _inmemory_hash(event: MarketEventEnvelope) -> str:
    source = InMemoryMarketDataSource(
        events=(event,),
        source_id="hash-test",
        source_version="v1",
        resolution=Resolution.DAILY,
    )
    return source.get_manifest().content_hash


# ---------------------------------------------------------------------------
# B1：InMemory content_hash 必须覆盖 OHLCV
# ---------------------------------------------------------------------------


class TestInMemoryContentHashCoversOhlcv:
    """只改行情数值，``content_hash`` 必须变化。"""

    def test_changing_close_changes_hash(self):
        """只改某 Bar 的 close → content_hash 必变（B1 的核心断言）。

        这正是原缺陷：三元组 Hash 下，改 close 后 Hash 完全不变。
        """
        base = _inmemory_hash(_daily_event(close=10.1))
        mutated = _inmemory_hash(_daily_event(close=10.5))
        assert base != mutated, (
            "只改 close 必须改变 InMemory content_hash；"
            "Hash 不变说明行情数值未参与输入身份"
        )

    @pytest.mark.parametrize(
        "field,value",
        [
            ("close", 10.55),
            ("open_px", 9.8),
            ("high", 11.0),
            ("low", 9.0),
            ("volume", 20_000.0),
            ("pre_close", 9.7),
        ],
    )
    def test_each_ohlcv_field_changes_hash(self, field, value):
        """OHLCV/pre_close 任一字段变化都必须改变 Hash。"""
        base = _inmemory_hash(_daily_event())
        mutated = _inmemory_hash(_daily_event(**{field: value}))
        assert base != mutated, f"{field} 变化必须改变 InMemory content_hash"

    def test_identical_input_yields_identical_hash(self):
        """同样的输入必须得到同样的 Hash（Hash 必须确定性）。"""
        assert _inmemory_hash(_daily_event()) == _inmemory_hash(_daily_event())

    def test_same_close_different_open_differs(self):
        """同 close、不同 open 必须不同 Hash —— 开盘价是执行价基准。"""
        a = _inmemory_hash(_daily_event(open_px=9.5, close=10.1))
        b = _inmemory_hash(_daily_event(open_px=10.0, close=10.1))
        assert a != b

    def test_metadata_participates_in_hash(self):
        """``metadata`` 已纳入 ``_manifest_identity_tuple``，改动必变 Hash。"""
        plain = _inmemory_hash(_daily_event(metadata={"is_st": False}))
        st = _inmemory_hash(_daily_event(metadata={"is_st": True}))
        assert plain != st, "metadata.is_st 变化必须改变 InMemory content_hash"

    def test_available_at_participates_in_hash(self):
        """``available_at`` 是 PIT 可用性，必须参与 Hash。"""
        from datetime import timedelta

        base_event = _daily_event()
        shifted = replace_event(
            base_event, available_at=base_event.available_at + timedelta(minutes=1)
        )
        assert _inmemory_hash(base_event) != _inmemory_hash(shifted), (
            "available_at 变化必须改变 InMemory content_hash"
        )

    def test_hash_covers_multiple_events(self):
        """多事件源中改任一条的价格，整体 Hash 必变。"""
        def build(second_close: float) -> str:
            return InMemoryMarketDataSource(
                events=(
                    _daily_event(event_id="bar:1"),
                    _daily_event(event_id="bar:2", close=second_close),
                ),
                source_id="hash-test",
                source_version="v1",
                resolution=Resolution.DAILY,
            ).get_manifest().content_hash

        assert build(10.1) != build(10.9)

    def test_timebar_payload_ohlcv_covered(self):
        """区间 Bar 载荷同样必须覆盖 OHLCV。"""
        def envelope(close: float) -> MarketEventEnvelope:
            return envelope_for_time_bar(
                event_id="tb:1",
                symbol_id="600519",
                exchange="sh",
                payload=TimeBarPayload(
                    interval_start=shanghai_dt(TRADING_DATE, 9, 30),
                    interval_end=shanghai_dt(TRADING_DATE, 9, 31),
                    open=10.0,
                    high=max(10.0, close) + 0.2,
                    low=9.9,
                    close=close,
                    volume=10_000.0,
                ),
                source_id="hash-test",
                source_version="v1",
            )

        assert _inmemory_hash(envelope(10.1)) != _inmemory_hash(envelope(10.4))


def replace_event(event: MarketEventEnvelope, **changes) -> MarketEventEnvelope:
    """返回替换了指定字段的事件副本。"""
    from dataclasses import replace

    return replace(event, **changes)


# ---------------------------------------------------------------------------
# B2：Jsonl 必须解析 metadata
# ---------------------------------------------------------------------------


def _jsonl_record(**overrides) -> dict:
    """一条完整的 JSONL 事件记录（含 metadata）。"""
    record: dict = {
        "event_id": "bar:20240102:600519",
        "event_type": "bar",
        "symbol_id": "600519",
        "exchange": "sh",
        "trading_date": TRADING_DATE,
        "event_timestamp": "2024-01-02T15:00:00+08:00",
        "available_at": "2024-01-02T15:00:00+08:00",
        "timestamp_precision": "date",
        "resolution": "daily",
        "source_id": "jsonl-test",
        "source_version": "v1",
        "sequence_no": 1,
        "metadata": {
            "is_st": True,
            "is_suspended": False,
            "limit_up_price": 11.0,
            "limit_down_price": 9.0,
            "no_limit": False,
            "trading_days_since_list": 120,
            "list_date": 20200101,
            "mark_price": 10.1,
        },
        "payload": {
            "open": 10.0,
            "high": 10.2,
            "low": 9.9,
            "close": 10.1,
            "volume": 10_000.0,
            "amount": 100_500.0,
            "pre_close": 10.0,
        },
    }
    record.update(overrides)
    return record


def _write_jsonl(tmp_path, record: dict, name: str = "events.jsonl"):
    path = tmp_path / name
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _read_single_event(tmp_path, record: dict) -> MarketEventEnvelope:
    path = _write_jsonl(tmp_path, record)
    events = list(JsonlMarketDataSource(path).iter_events())
    assert len(events) == 1
    return events[0]


class TestJsonlParsesMetadata:
    """``_envelope_of`` 必须把 ``rec["metadata"]`` 传给 ``MarketEventEnvelope``。"""

    def test_metadata_is_populated(self, tmp_path):
        """B2 核心断言：``envelope.metadata`` 非空。"""
        event = _read_single_event(tmp_path, _jsonl_record())
        assert event.metadata is not None, (
            "Jsonl 事件必须携带 metadata；"
            "丢失会导致 is_st / 涨跌停 / mark_price 在执行侧消失"
        )
        assert event.metadata, "metadata 不得为空字典"

    def test_metadata_fields_match_source_record(self, tmp_path):
        """``envelope.metadata`` 的每个字段必须与源记录逐项一致。"""
        record = _jsonl_record()
        event = _read_single_event(tmp_path, record)
        assert event.metadata == record["metadata"], (
            f"metadata 不得被改写或裁剪：envelope={event.metadata} "
            f"record={record['metadata']}"
        )

    @pytest.mark.parametrize(
        "key,expected",
        [
            ("is_st", True),
            ("is_suspended", False),
            ("limit_up_price", 11.0),
            ("limit_down_price", 9.0),
            ("no_limit", False),
            ("trading_days_since_list", 120),
            ("list_date", 20200101),
            ("mark_price", 10.1),
        ],
    )
    def test_each_execution_field_survives(self, tmp_path, key, expected):
        """执行侧逐字段校验（不是只断言非空）。"""
        event = _read_single_event(tmp_path, _jsonl_record())
        assert event.metadata is not None
        assert event.metadata[key] == expected

    def test_missing_metadata_is_none_not_error(self, tmp_path):
        """源记录没有 metadata 时不得报错，``metadata`` 为 ``None``。"""
        record = _jsonl_record()
        del record["metadata"]
        event = _read_single_event(tmp_path, record)
        assert event.metadata is None

    def test_metadata_survives_timebar_records(self, tmp_path):
        """区间 Bar 记录同样保留 metadata。"""
        record = _jsonl_record(
            event_id="tb:1",
            event_timestamp="2024-01-02T09:31:00+08:00",
            available_at="2024-01-02T09:31:00+08:00",
            timestamp_precision="second",
            resolution="minute",
            payload={
                "interval_start": "2024-01-02T09:30:00+08:00",
                "interval_end": "2024-01-02T09:31:00+08:00",
                "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
                "volume": 10_000.0,
            },
        )
        event = _read_single_event(tmp_path, record)
        assert isinstance(event.payload, TimeBarPayload)
        assert event.metadata == record["metadata"]


class TestJsonlContentHashCoversMetadata:
    """metadata 必须参与 content_hash（与 ``_manifest_identity_tuple`` 一致）。"""

    def _hash(self, tmp_path, record: dict) -> str:
        path = _write_jsonl(tmp_path, record)
        return JsonlMarketDataSource(path).get_manifest().content_hash

    def test_metadata_change_changes_hash(self, tmp_path):
        """metadata 变化 → content_hash 变化。"""
        base = self._hash(tmp_path, _jsonl_record())
        mutated_record = _jsonl_record()
        mutated_record["metadata"] = dict(mutated_record["metadata"])
        mutated_record["metadata"]["is_st"] = False
        assert self._hash(tmp_path, mutated_record) != base, (
            "metadata.is_st 变化必须改变 Jsonl content_hash"
        )

    def test_mark_price_change_changes_hash(self, tmp_path):
        """``mark_price`` 影响盯市估值，必须参与 Hash。"""
        base = self._hash(tmp_path, _jsonl_record())
        mutated = _jsonl_record()
        mutated["metadata"] = dict(mutated["metadata"])
        mutated["metadata"]["mark_price"] = 10.5
        assert self._hash(tmp_path, mutated) != base

    def test_limit_price_change_changes_hash(self, tmp_path):
        """涨跌停价影响规则判定，必须参与 Hash。"""
        base = self._hash(tmp_path, _jsonl_record())
        mutated = _jsonl_record()
        mutated["metadata"] = dict(mutated["metadata"])
        mutated["metadata"]["limit_up_price"] = 12.0
        assert self._hash(tmp_path, mutated) != base

    def test_adding_metadata_changes_hash(self, tmp_path):
        """原本无 metadata、加上 metadata 必须改变 Hash。"""
        without = _jsonl_record()
        del without["metadata"]
        base = self._hash(tmp_path, without)
        assert self._hash(tmp_path, _jsonl_record()) != base

    def test_payload_close_change_changes_hash(self, tmp_path):
        """payload 的 close 变化必须改变 Hash（与 B1 同一要求）。"""
        base = self._hash(tmp_path, _jsonl_record())
        mutated = _jsonl_record()
        mutated["payload"] = dict(mutated["payload"])
        mutated["payload"]["close"] = 10.9
        assert self._hash(tmp_path, mutated) != base

    def test_metadata_round_trip_is_stable(self, tmp_path):
        """同一记录重复读取必须得到同一 Hash（确定性）。"""
        record = _jsonl_record()
        assert self._hash(tmp_path, record) == self._hash(tmp_path, record)