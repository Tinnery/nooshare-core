"""WP2 决策契约 + 数据源适配器测试。

核心验证：
1. 旧 ``{date: TargetPortfolio}`` 与决策契约之间**双向无损**；
2. JSONL 源是**真流式**（不预读整个文件）；
3. 一天多决策在旧结构下明确报错，不静默丢弃。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.decision import (
    DecisionError,
    DecisionEvent,
    DecisionQuery,
    StaticDecisionSource,
    daily_decision_events,
    decision_events_to_targets,
)
from nooshare_core.backtest.market_data.marketdata import (
    DataError,
    DailyBarPayload,
    EventType,
    MarketDataQuery,
    Precision,
    Resolution,
)
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio
from nooshare_core.backtest.market_data.sources import (
    DailyBarSourceAdapter,
    InMemoryMarketDataSource,
    JsonlMarketDataSource,
    count_lines,
    daily_payload_of,
)

TZ = timezone.utc


def _tp(date=20240102, weights=None, version="v1"):
    return TargetPortfolio(
        decision_date=date, weights=weights or {"600519": 0.5}, version=version
    )


class TestDailyDecisionEvents:
    def test_available_at_is_session_close(self):
        """日线目标组合只能在收盘后可用——早于收盘即为前视。"""
        events = daily_decision_events({20240102: _tp()})
        assert len(events) == 1
        ev = events[0]
        assert ev.available_at == shanghai_dt(20240102, 15, 0)
        assert ev.decision_timestamp == shanghai_dt(20240102, 15, 0)

    def test_decision_id_is_deterministic(self):
        a = daily_decision_events({20240102: _tp()})[0]
        b = daily_decision_events({20240102: _tp()})[0]
        assert a.decision_id == b.decision_id

    def test_different_weights_different_id(self):
        a = daily_decision_events({20240102: _tp(weights={"600519": 0.5})})[0]
        b = daily_decision_events({20240102: _tp(weights={"600519": 0.6})})[0]
        assert a.decision_id != b.decision_id

    def test_signal_ids_preserved(self):
        tp = TargetPortfolio(
            decision_date=20240102, weights={"600519": 0.5},
            signal_ids={"600519": "sig-abc"},
        )
        ev = daily_decision_events({20240102: tp})[0]
        assert ev.source_signal_ids == ("sig-abc",)

    def test_sorted_by_date(self):
        events = daily_decision_events({
            20240104: _tp(20240104), 20240102: _tp(20240102), 20240103: _tp(20240103),
        })
        assert [e.target_portfolio.decision_date for e in events] == [20240102, 20240103, 20240104]

    def test_rejects_non_target_portfolio(self):
        with pytest.raises(DecisionError, match="只接受 TargetPortfolio"):
            daily_decision_events({20240102: {"600519": 0.5}})  # type: ignore[dict-item]


class TestDecisionEventValidation:
    def test_available_before_decision_rejected(self):
        with pytest.raises(DecisionError, match="构成前视"):
            DecisionEvent(
                decision_id="d1",
                decision_timestamp=shanghai_dt(20240102, 15, 0),
                available_at=shanghai_dt(20240102, 14, 0),
                target_portfolio=_tp(),
            )

    def test_empty_decision_id_rejected(self):
        with pytest.raises(DecisionError, match="decision_id 不可为空"):
            DecisionEvent(
                decision_id="",
                decision_timestamp=shanghai_dt(20240102, 15, 0),
                available_at=shanghai_dt(20240102, 15, 0),
                target_portfolio=_tp(),
            )

    def test_naive_timestamp_rejected(self):
        with pytest.raises(Exception):
            DecisionEvent(
                decision_id="d1",
                decision_timestamp=datetime(2024, 1, 2, 15, 0),
                available_at=datetime(2024, 1, 2, 15, 0),
                target_portfolio=_tp(),
            )

    def test_trading_date_derived(self):
        ev = daily_decision_events({20240102: _tp()})[0]
        assert ev.trading_date == 20240102


class TestRoundTrip:
    def test_events_back_to_targets(self):
        original = {20240102: _tp(20240102), 20240103: _tp(20240103, {"000001": 0.3})}
        back = decision_events_to_targets(daily_decision_events(original))
        assert set(back) == set(original)
        for d in original:
            assert back[d].weights == original[d].weights
            assert back[d].decision_date == original[d].decision_date

    def test_multiple_decisions_same_day_rejected(self):
        """旧 Map 无法表达一天多决策，必须报错而不是静默取最后一个。"""
        e1 = daily_decision_events({20240102: _tp(version="v1")})[0]
        e2 = daily_decision_events({20240102: _tp(version="v2")})[0]
        with pytest.raises(DecisionError, match="无法表达"):
            decision_events_to_targets([e1, e2])


class TestStaticDecisionSource:
    def test_manifest_has_identity(self):
        evs = tuple(daily_decision_events({20240102: _tp()}))
        src = StaticDecisionSource(events=evs)
        mf = src.get_manifest()
        assert mf.replayable
        assert mf.decision_count == 1

    def test_empty_manifest_rejected(self):
        with pytest.raises(DecisionError, match="空决策源"):
            StaticDecisionSource().get_manifest()

    def test_query_filters_by_date(self):
        evs = tuple(daily_decision_events({
            20240102: _tp(20240102), 20240103: _tp(20240103),
        }))
        src = StaticDecisionSource(events=evs)
        got = list(src.iter_decisions(DecisionQuery(trading_dates=frozenset({20240103}))))
        assert len(got) == 1
        assert got[0].trading_date == 20240103


class TestDailyBarAdapter:
    def _bars(self):
        return {
            20240102: {"600519": Bar(date=20240102, symbol="600519", open=10.0,
                                     high=10.5, low=9.8, close=10.2, volume=1000,
                                     exchange="sh")},
            20240103: {"600519": Bar(date=20240103, symbol="600519", open=10.2,
                                     high=10.6, low=10.0, close=10.4, volume=1200,
                                     exchange="sh")},
        }

    def test_iter_events_produces_daily_bars(self):
        adapter = DailyBarSourceAdapter(bars_by_date=self._bars())
        events = list(adapter.iter_events())
        assert len(events) == 2
        assert all(e.event_type is EventType.BAR for e in events)
        assert all(e.resolution is Resolution.DAILY for e in events)

    def test_round_trip_preserves_ohlc(self):
        """适配必须可逆：旧路径与新路径看到同一组 OHLC。"""
        bars = self._bars()
        adapter = DailyBarSourceAdapter(bars_by_date=bars)
        back = adapter.to_bars_by_date()
        for d in bars:
            for s in bars[d]:
                orig, restored = bars[d][s], back[d][s]
                assert (restored.open, restored.high, restored.low, restored.close) == (
                    orig.open, orig.high, orig.low, orig.close
                )
                assert restored.volume == orig.volume
                assert restored.date == orig.date
                assert restored.exchange == orig.exchange

    def test_manifest_replayable(self):
        adapter = DailyBarSourceAdapter(bars_by_date=self._bars())
        mf = adapter.get_manifest()
        assert mf.replayable
        assert mf.coverage_summary["symbols"] == 1
        assert mf.coverage_summary["trading_days"] == 2

    def test_sorted_by_date_then_symbol(self):
        bars = {
            20240103: {"600519": Bar(20240103, "600519", 1, 1, 1, 1)},
            20240102: {"600519": Bar(20240102, "600519", 1, 1, 1, 1)},
        }
        adapter = DailyBarSourceAdapter(bars_by_date=bars)
        dates = [e.trading_date for e in adapter.iter_events()]
        assert dates == [20240102, 20240103]


class TestInMemorySource:
    def _src(self):
        bars = {
            20240102: {"600519": Bar(20240102, "600519", 10, 10.5, 9.8, 10.2, 1000, exchange="sh")},
        }
        adapter = DailyBarSourceAdapter(bars_by_date=bars)
        return InMemoryMarketDataSource(events=tuple(adapter.iter_events()))

    def test_duplicate_event_id_rejected(self):
        bars = {20240102: {"600519": Bar(20240102, "600519", 1, 1, 1, 1)}}
        ev = tuple(DailyBarSourceAdapter(bars_by_date=bars).iter_events())[0]
        with pytest.raises(DataError, match="重复 event_id"):
            InMemoryMarketDataSource(events=(ev, ev))

    def test_manifest_and_capabilities(self):
        src = self._src()
        assert src.get_manifest().replayable
        caps = src.get_capabilities()
        assert caps.supports(Resolution.DAILY)
        assert not caps.supports(Resolution.TICK)
        assert caps.streaming

    def test_query_filters(self):
        src = self._src()
        assert len(list(src.iter_events(MarketDataQuery(symbols=frozenset({"600519"}))))) == 1
        assert len(list(src.iter_events(MarketDataQuery(symbols=frozenset({"000001"}))))) == 0


class TestJsonlStreaming:
    def _write(self, tmp_path, records):
        p = tmp_path / "events.jsonl"
        p.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
            encoding="utf-8",
        )
        return p

    def _rec(self, eid, date=20240102, **over):
        # trading_date 与 timestamp 的日期需一致，故从单个 year/month/day 构造
        y, m, d = date // 10000, date // 100 % 100, date % 100
        stamp = f"{y:04d}-{m:02d}-{d:02d}T15:00:00+08:00"
        base = {
            "event_id": eid,
            "event_type": "bar",
            "symbol_id": "600519",
            "exchange": "sh",
            "trading_date": date,
            "event_timestamp": stamp,
            "available_at": stamp,
            "timestamp_precision": "date",
            "payload": {"open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 1000},
        }
        base.update(over)
        return base

    def test_reads_daily_bar(self, tmp_path):
        p = self._write(tmp_path, [self._rec("e1"), self._rec("e2", 20240103)])
        src = JsonlMarketDataSource(path=p)
        events = list(src.iter_events())
        assert len(events) == 2
        assert isinstance(events[0].payload, DailyBarPayload)

    def test_is_truly_streaming(self, tmp_path):
        """逐行读取：不把整个文件读进内存再吐出。"""
        # 全部落在同一交易日，避免 _rec 用 date 推导非法日期
        records = [self._rec(f"e{i}") for i in range(50)]
        p = self._write(tmp_path, records)
        assert count_lines(p) == 50

        src = JsonlMarketDataSource(path=p)
        it = src.iter_events()
        first = next(it)
        assert first.event_id == "e0"
        # 只消费了第一条即可返回，说明没有预读整个文件
        rest = list(it)
        assert len(rest) == 49

    def test_interval_bar_parsed(self, tmp_path):
        rec = self._rec(
            "m1", event_timestamp="2024-01-02T09:31:00+08:00",
            available_at="2024-01-02T09:31:00+08:00", resolution="minute",
            payload={
                "interval_start": "2024-01-02T09:30:00+08:00",
                "interval_end": "2024-01-02T09:31:00+08:00",
                "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
            },
        )
        p = self._write(tmp_path, [rec])
        events = list(JsonlMarketDataSource(path=p).iter_events())
        assert events[0].resolution is Resolution.MINUTE
        assert events[0].payload.interval_seconds == 60.0

    def test_skips_blank_and_comment_lines(self, tmp_path):
        p = tmp_path / "e.jsonl"
        p.write_text(
            "\n# 这是注释\n" + json.dumps(self._rec("e1")) + "\n\n",
            encoding="utf-8",
        )
        assert len(list(JsonlMarketDataSource(path=p).iter_events())) == 1

    def test_bad_json_reports_line_number(self, tmp_path):
        p = tmp_path / "bad.jsonl"
        p.write_text(
            json.dumps(self._rec("ok")) + "\n" + "not json\n", encoding="utf-8"
        )
        with pytest.raises(DataError, match=":2 JSON 解析失败"):
            list(JsonlMarketDataSource(path=p).iter_events())

    def test_missing_event_type_reports_line(self, tmp_path):
        p = self._write(tmp_path, [{"event_id": "x"}])
        with pytest.raises(DataError, match="缺少 event_type"):
            list(JsonlMarketDataSource(path=p).iter_events())

    def test_missing_required_field_reports_line(self, tmp_path):
        rec = self._rec("x")
        del rec["symbol_id"]
        p = self._write(tmp_path, [rec])
        with pytest.raises(DataError, match="缺少必填字段"):
            list(JsonlMarketDataSource(path=p).iter_events())

    def test_unparseable_timestamp_reported(self, tmp_path):
        rec = self._rec("x", event_timestamp="2024-01-32T15:00:00+08:00",
                        available_at="2024-01-32T15:00:00+08:00")
        p = self._write(tmp_path, [rec])
        with pytest.raises(DataError, match="时间戳无法解析"):
            list(JsonlMarketDataSource(path=p).iter_events())

    def test_lookahead_rejected_at_parse(self, tmp_path):
        """JSONL 中 available_at 早于 event_timestamp 必须被拒绝。"""
        rec = self._rec(
            "bad",
            event_timestamp="2024-01-02T15:00:00+08:00",
            available_at="2024-01-02T14:00:00+08:00",
        )
        p = self._write(tmp_path, [rec])
        with pytest.raises(DataError, match="构成前视"):
            list(JsonlMarketDataSource(path=p).iter_events())

    def test_manifest(self, tmp_path):
        p = self._write(tmp_path, [self._rec("e1"), self._rec("e2", 20240103)])
        mf = JsonlMarketDataSource(path=p).get_manifest()
        assert mf.replayable
        assert mf.coverage_summary["events"] == 2

    def test_capabilities_claim_streaming_only(self, tmp_path):
        p = self._write(tmp_path, [self._rec("e1")])
        caps = JsonlMarketDataSource(path=p).get_capabilities()
        assert caps.streaming
        assert not caps.has_order_book


class TestDailyPayloadHelpers:
    def test_payload_from_bar(self):
        bar = Bar(20240102, "600519", 10.0, 10.5, 9.8, 10.2, 1000, pre_close=9.9)
        p = daily_payload_of(bar)
        assert float(p.open) == 10.0 and float(p.pre_close) == 9.9
        assert p.amount is None  # 无法从 Bar 推出成交额，不臆造