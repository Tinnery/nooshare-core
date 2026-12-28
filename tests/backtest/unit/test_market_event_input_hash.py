"""完整输入 Hash。

Review Thread OIIO：只改执行关键字段而 content_hash 不变是危险的。
本测试对每个字段做变异，断言 Hash 必变。
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from nooshare_core.backtest.domain.models import Bar
from nooshare_core.backtest.market_data.marketdata import (
    DailyBarPayload,
    MarketEventEnvelope,
    EventType,
    Precision,
    Resolution,
    envelope_for_daily_bar,
)
from nooshare_core.backtest.market_data.sources import DailyBarSourceAdapter, JsonlMarketDataSource


BASE_BAR = Bar(
    date=20240102, symbol="600519", open=10.0, high=10.2, low=9.9, close=10.1,
    volume=10000, pre_close=10.0, mark_price=10.1,
    is_st=False, is_suspended=False, no_limit=False,
    limit_up_price=11.0, limit_down_price=9.0,
    trading_days_since_list=100, list_date=20200101,
    canonical_id="sh600519", exchange="sh",
)


def _daily_hash(bar):
    return DailyBarSourceAdapter(
        bars_by_date={20240102: {"600519": bar}}
    ).get_manifest().content_hash


class TestFullBarHash:
    """DailyBarSourceAdapter: 任一执行字段变化 → Hash 变化。"""

    @pytest.mark.parametrize("field,value", [
        ("open", 9.5),
        ("high", 11.0),
        ("low", 9.0),
        ("close", 10.5),
        ("volume", 20000),
        ("pre_close", 9.8),
        ("mark_price", 10.5),
        ("is_st", True),
        ("is_suspended", True),
        ("no_limit", True),
        ("limit_up_price", 12.0),
        ("limit_down_price", 8.0),
        ("trading_days_since_list", 5),
        ("list_date", 20210101),
        ("canonical_id", "other"),
        ("exchange", "sz"),
    ])
    def test_each_execution_field_changes_hash(self, field, value):
        base = _daily_hash(BASE_BAR)
        mutated = _daily_hash(replace(BASE_BAR, **{field: value}))
        assert base != mutated, f"{field} 变化必须改变 content_hash"

    def test_same_input_same_hash(self):
        assert _daily_hash(BASE_BAR) == _daily_hash(BASE_BAR)


class TestFullEventInputHash:
    """JsonlMarketDataSource: envelope 元数据变化 → Hash 变化。"""

    def _jsonl_hash(self, overrides):
        rec = {
            "event_id": "bar:1", "event_type": "bar", "symbol_id": "600519",
            "exchange": "sh", "trading_date": 20240102,
            "event_timestamp": "2024-01-02T15:00:00+08:00",
            "available_at": "2024-01-02T15:00:00+08:00",
            "timestamp_precision": "date", "resolution": "daily",
            "source_id": "test", "source_version": "v1",
            "sequence_no": 1,
            "payload": {"open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
                        "volume": 10000, "amount": 100000.0, "pre_close": 10.0},
        }
        rec.update(overrides)
        return rec

    def test_event_metadata_changes_hash(self, tmp_path):
        def h(rec):
            f = tmp_path / "e.jsonl"
            f.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            return JsonlMarketDataSource(f).get_manifest().content_hash

        base = self._jsonl_hash({})
        variants = [
            {"available_at": "2024-01-02T15:01:00+08:00"},
            {"event_timestamp": "2024-01-02T14:59:00+08:00"},
            {"source_id": "other"},
            {"source_version": "v2"},
            {"sequence_no": 2},
            {"timestamp_precision": "second"},
        ]
        for ov in variants:
            assert h(self._jsonl_hash(ov)) != base, f"{ov} 必须改变 Hash"

    def test_amount_change_alters_hash(self, tmp_path):
        def h(amount):
            rec = self._jsonl_hash({})
            rec["payload"]["amount"] = amount
            f = tmp_path / "a.jsonl"
            f.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            return JsonlMarketDataSource(f).get_manifest().content_hash
        assert h(100000.0) != h(200000.0), "amount 变化必须改变 Hash"


class TestInMemoryFullHash:
    """P2-9 回归：InMemoryMarketDataSource 必须用完整事件元组计算 content_hash。

    原实现只哈希 ``(event_id, symbol_id, trading_date)``，行情数值与
    envelope 元数据都不参与，换价格而 Hash 不变。
    """

    def _event(self, **overrides):
        """构造一条日线事件（payload 用真实的 ``DailyBarPayload``）。"""
        from dataclasses import replace

        base = envelope_for_daily_bar(
            event_id="evt1",
            symbol_id="600519",
            exchange="sh",
            trading_date=20240102,
            payload=DailyBarPayload(
                open=10.0, high=10.2, low=9.9, close=10.1,
                volume=10_000, amount=100_000.0, pre_close=10.0,
            ),
            source_id="test",
            source_version="v1",
            metadata={"is_st": False},
        )
        return replace(base, **overrides) if overrides else base

    def _hash(self, event):
        from nooshare_core.backtest.market_data.sources import InMemoryMarketDataSource

        return InMemoryMarketDataSource(
            events=(event,),
            source_id="test",
            source_version="v1",
            resolution=Resolution.DAILY,
        ).get_manifest().content_hash

    def test_inmemory_hash_covers_full_envelope(self):
        """envelope 元数据（available_at / source_id）变化必须改变 Hash。"""
        from datetime import timedelta

        base = self._event()
        hash1 = self._hash(base)

        hash2 = self._hash(self._event(available_at=base.available_at + timedelta(minutes=1)))
        assert hash1 != hash2, "改变 available_at 必须改变 InMemory content_hash"

        hash3 = self._hash(self._event(source_id="other"))
        assert hash1 != hash3, "改变 source_id 必须改变 InMemory content_hash"

    def test_inmemory_hash_covers_metadata(self):
        """metadata（执行侧 is_st / 涨跌停等）变化必须改变 Hash。"""
        hash1 = self._hash(self._event(metadata={"is_st": False}))
        hash2 = self._hash(self._event(metadata={"is_st": True}))
        assert hash1 != hash2, "改变 metadata 必须改变 InMemory content_hash"

    def test_inmemory_hash_covers_payload_values(self):
        """payload 数值（OHLCV）变化必须改变 Hash —— 原缺陷的核心。"""
        from dataclasses import replace

        base = self._event()
        hash1 = self._hash(base)
        for close in (10.5, 11.0):
            mutated = replace(
                base,
                payload=replace(base.payload, close=close),
            )
            assert self._hash(mutated) != hash1, f"close={close} 必须改变 Hash"


class TestJsonlMetadataParsing:
    """P2-9 回归：JsonlMarketDataSource 必须解析并保存 metadata 字段。

    原缺陷：``_envelope_of`` 构造 ``MarketEventEnvelope`` 时没有传
    ``metadata``。manifest Hash 含 metadata、事件对象却没有，执行侧的
    ``is_st`` / 涨跌停 / ``mark_price`` 在执行路径上丢失。
    """

    METADATA = {
        "is_st": True,
        "is_suspended": False,
        "limit_up_price": 11.0,
        "limit_down_price": 9.0,
        "no_limit": False,
        "trading_days_since_list": 120,
        "list_date": 20200101,
        "mark_price": 10.1,
    }

    _OMIT = object()

    def _record(self, metadata=_OMIT):
        if metadata is TestJsonlMetadataParsing._OMIT:
            metadata = self.METADATA
        rec = {
            "event_id": "bar:1",
            "event_type": "bar",
            "symbol_id": "600519",
            "exchange": "sh",
            "trading_date": 20240102,
            "event_timestamp": "2024-01-02T15:00:00+08:00",
            "available_at": "2024-01-02T15:00:00+08:00",
            "timestamp_precision": "date",
            "resolution": "daily",
            "source_id": "test",
            "source_version": "v1",
            "sequence_no": 1,
            "payload": {
                "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
                "volume": 10_000, "amount": 100_000.0, "pre_close": 10.0,
            },
        }
        if metadata is not None:
            rec["metadata"] = metadata
        return rec

    def _write(self, tmp_path, rec):
        f = tmp_path / "test.jsonl"
        f.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        return JsonlMarketDataSource(f)

    def test_jsonl_parses_metadata_field(self, tmp_path):
        """``envelope.metadata`` 必须非空且字段与源记录一致。"""
        source = self._write(tmp_path, self._record())
        events = list(source.iter_events())
        assert len(events) == 1

        event = events[0]
        assert event.metadata is not None, "metadata 必须被解析"
        assert event.metadata == self.METADATA, (
            f"metadata 不得被改写或裁剪：{event.metadata}"
        )

    def test_jsonl_metadata_affects_hash(self, tmp_path):
        """metadata 变化必须改变 content_hash。"""
        def h(metadata):
            return self._write(tmp_path, self._record(metadata)).get_manifest().content_hash

        base = h(self.METADATA)
        mutated = dict(self.METADATA, is_st=False)
        assert h(mutated) != base, "metadata.is_st 变化必须改变 content_hash"
        assert h(dict(self.METADATA, mark_price=10.5)) != base, (
            "metadata.mark_price 变化必须改变 content_hash"
        )

    def test_jsonl_handles_missing_metadata(self, tmp_path):
        """源记录没有 metadata 时不得报错，``metadata`` 为 ``None``。"""
        source = self._write(tmp_path, self._record(metadata=None))
        event = list(source.iter_events())[0]
        assert event.metadata is None
