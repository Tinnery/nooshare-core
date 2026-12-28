"""WP1 多分辨率行情契约测试。

重点不是"字段能存进去"，而是**契约能挡住前视与混淆**：
- available_at 早于 event_timestamp → 拒绝；
- TimeBar 的 available_at 早于区间结束 → 拒绝；
- 逐笔成交被伪装成 Bar → 拒绝；
- 收盘价被塞进分钟 Bar 的 open → 拒绝。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.marketdata import (
    BarSemantics,
    BookLevel,
    Completeness,
    DailyBarPayload,
    DataError,
    EventType,
    MarketDataCapabilities,
    MarketDataManifest,
    MarketDataQuery,
    MarketEventEnvelope,
    OrderAction,
    OrderBookSnapshotPayload,
    OrderEventPayload,
    Precision,
    Resolution,
    Side,
    SortQuality,
    TimeBarPayload,
    TradeTickPayload,
    envelope_for_daily_bar,
    envelope_for_time_bar,
    stable_hash_of,
    validate_event_sequence,
)


def _daily(**kw):
    """构造日线信封。event_timestamp / available_at 可被覆盖以测试校验。"""
    event_ts = kw.pop("event_timestamp", shanghai_dt(20240102, 15, 0))
    avail_ts = kw.pop("available_at", shanghai_dt(20240102, 15, 0))
    base = dict(
        event_id="e1", symbol_id="600519", exchange="sh", trading_date=20240102,
        payload=DailyBarPayload(open=10.0, high=10.5, low=9.8, close=10.2),
        source_id="src", source_version="v1",
    )
    base.update(kw)
    return MarketEventEnvelope(
        event_type=EventType.BAR,
        event_timestamp=event_ts,
        available_at=avail_ts,
        timestamp_precision=Precision.DATE,
        resolution=Resolution.DAILY,
        **base,
    )


class TestEnvelopeIdentity:
    def test_empty_event_id_rejected(self):
        with pytest.raises(DataError, match="event_id 不可为空"):
            _daily(event_id="")

    def test_empty_source_id_rejected(self):
        with pytest.raises(DataError, match="source_id 不可为空"):
            _daily(source_id="")

    def test_empty_source_version_rejected(self):
        with pytest.raises(DataError, match="source_version 不可为空"):
            _daily(source_version="")


class TestNoLookahead:
    def test_available_before_event_rejected(self):
        """available_at 早于 event_timestamp 是直接的前视，必须拒绝。"""
        with pytest.raises(DataError, match="构成前视"):
            _daily(available_at=shanghai_dt(20240102, 14, 0))

    def test_equal_timestamps_allowed(self):
        ev = _daily()
        assert ev.available_at == ev.event_timestamp

    def test_naive_event_timestamp_rejected(self):
        with pytest.raises(ValueError, match="必须带时区"):
            _daily(event_timestamp=datetime(2024, 1, 2, 15, 0))

    def test_timebar_available_before_interval_end_rejected(self):
        """分钟 Bar 在区间结束前不可能完整，提前可用即前视。"""
        payload = TimeBarPayload(
            interval_start=shanghai_dt(20240102, 9, 30),
            interval_end=shanghai_dt(20240102, 9, 31),
            open=10.0, high=10.3, low=9.9, close=10.2,
        )
        # event_timestamp == available_at == 09:30，二者一致不触发时间倒挂，
        # 唯一问题是 available_at 早于区间结束 —— 必须单独被 TimeBar 规则拦住。
        with pytest.raises(DataError, match="available_at 早于区间结束"):
            MarketEventEnvelope(
                event_id="b1", event_type=EventType.BAR, symbol_id="600519",
                exchange="sh", trading_date=20240102,
                event_timestamp=shanghai_dt(20240102, 9, 30),
                available_at=shanghai_dt(20240102, 9, 30),
                timestamp_precision=Precision.SECOND,
                source_id="s", source_version="v1", payload=payload,
                resolution=Resolution.MINUTE,
            )

    def test_timebar_default_available_at_is_interval_end(self):
        payload = TimeBarPayload(
            interval_start=shanghai_dt(20240102, 9, 30),
            interval_end=shanghai_dt(20240102, 9, 31),
            open=10.0, high=10.3, low=9.9, close=10.2,
        )
        ev = envelope_for_time_bar(
            event_id="b1", symbol_id="600519", exchange="sh",
            payload=payload, source_id="s", source_version="v1",
        )
        assert ev.available_at == payload.interval_end
        assert ev.event_timestamp == payload.interval_end
        assert ev.resolution is Resolution.MINUTE


class TestPayloadTypeSeparation:
    def test_trade_tick_cannot_be_marked_as_bar(self):
        """把逐笔成交标成 bar 会丢掉方向与队列语义，必须拒绝。"""
        with pytest.raises(DataError, match="不匹配"):
            MarketEventEnvelope(
                event_id="t1", event_type=EventType.BAR, symbol_id="600519",
                exchange="sh", trading_date=20240102,
                event_timestamp=shanghai_dt(20240102, 10, 0),
                available_at=shanghai_dt(20240102, 10, 0),
                timestamp_precision=Precision.SECOND,
                source_id="s", source_version="v1",
                payload=TradeTickPayload(price=10.0, volume=100),
                resolution=Resolution.TICK,
            )

    def test_order_event_cannot_be_marked_as_trade_tick(self):
        with pytest.raises(DataError, match="不匹配"):
            MarketEventEnvelope(
                event_id="o1", event_type=EventType.TRADE_TICK, symbol_id="600519",
                exchange="sh", trading_date=20240102,
                event_timestamp=shanghai_dt(20240102, 10, 0),
                available_at=shanghai_dt(20240102, 10, 0),
                timestamp_precision=Precision.SECOND,
                source_id="s", source_version="v1",
                payload=OrderEventPayload(
                    order_id="A1", action=OrderAction.SUBMIT, side=Side.BUY,
                    price=10.0, volume=100,
                ),
            )

    def test_trade_tick_is_not_a_bar(self):
        ev = MarketEventEnvelope(
            event_id="t1", event_type=EventType.TRADE_TICK, symbol_id="600519",
            exchange="sh", trading_date=20240102,
            event_timestamp=shanghai_dt(20240102, 10, 0),
            available_at=shanghai_dt(20240102, 10, 0),
            timestamp_precision=Precision.SECOND,
            source_id="s", source_version="v1",
            payload=TradeTickPayload(price=10.0, volume=100),
            resolution=Resolution.TICK,
        )
        assert ev.is_bar is False

    def test_source_side_absent_is_none_not_guessed(self):
        """源未提供主动方时必须是 None，不得臆测。"""
        tick = TradeTickPayload(price=10.0, volume=100)
        assert tick.side is None


class TestTimeBarValidation:
    def _tb(self, **kw):
        base = dict(
            interval_start=shanghai_dt(20240102, 9, 30),
            interval_end=shanghai_dt(20240102, 9, 31),
            open=10.0, high=10.3, low=9.9, close=10.2,
        )
        base.update(kw)
        return TimeBarPayload(**base)

    def test_inverted_interval_rejected(self):
        with pytest.raises(DataError, match="interval_end > interval_start"):
            self._tb(interval_end=shanghai_dt(20240102, 9, 30))

    def test_high_below_low_rejected(self):
        with pytest.raises(DataError, match="high"):
            self._tb(high=9.0, low=9.9, open=9.5, close=9.5)

    def test_open_outside_range_rejected(self):
        with pytest.raises(DataError, match="open"):
            self._tb(open=12.0)

    def test_close_outside_range_rejected(self):
        with pytest.raises(DataError, match="close"):
            self._tb(close=1.0)

    def test_interval_seconds(self):
        assert self._tb().interval_seconds == 60.0

    def test_left_closed_right_open_default(self):
        assert self._tb().semantics is BarSemantics.LEFT_CLOSED_RIGHT_OPEN


class TestOrderBookValidation:
    def test_bids_must_descend(self):
        with pytest.raises(DataError, match="降序"):
            OrderBookSnapshotPayload(bids=(BookLevel(10.1, 100), BookLevel(10.2, 200)))

    def test_asks_must_ascend(self):
        with pytest.raises(DataError, match="升序"):
            OrderBookSnapshotPayload(asks=(BookLevel(10.3, 100), BookLevel(10.2, 200)))

    def test_best_prices(self):
        ob = OrderBookSnapshotPayload(
            bids=(BookLevel(10.1, 100), BookLevel(10.0, 200)),
            asks=(BookLevel(10.2, 100), BookLevel(10.3, 200)),
        )
        assert ob.best_bid == 10.1
        assert ob.best_ask == 10.2

    def test_empty_book_best_prices_none(self):
        ob = OrderBookSnapshotPayload()
        assert ob.best_bid is None and ob.best_ask is None


class TestSortQuality:
    @pytest.mark.parametrize(
        "q,expected",
        [
            (SortQuality.EXCHANGE_SEQUENCE, True),
            (SortQuality.SOURCE_SEQUENCE, True),
            (SortQuality.TIMESTAMP_ONLY, False),
            (SortQuality.UNORDERED, False),
        ],
    )
    def test_deterministic_ties(self, q, expected):
        assert q.deterministic_ties is expected


class TestEventSequenceValidation:
    def _ev(self, eid, minute, seq=None):
        payload = DailyBarPayload(open=1.0, high=1.0, low=1.0, close=1.0)
        return MarketEventEnvelope(
            event_id=eid, event_type=EventType.BAR, symbol_id="600519",
            exchange="sh", trading_date=20240102,
            event_timestamp=shanghai_dt(20240102, 10, minute),
            available_at=shanghai_dt(20240102, 10, minute),
            timestamp_precision=Precision.SECOND,
            source_id="s", source_version="v1", payload=payload,
            sequence_no=seq,
        )

    def test_duplicate_event_id_rejected(self):
        with pytest.raises(DataError, match="事件重复"):
            validate_event_sequence([self._ev("a", 0), self._ev("a", 1)])

    def test_out_of_order_rejected(self):
        with pytest.raises(DataError, match="事件乱序"):
            validate_event_sequence([self._ev("a", 5), self._ev("b", 1)])

    def test_same_timestamp_different_ids_allowed(self):
        """同时间戳、无可靠序号时顺序不可判定，但不构成错误。"""
        problems = validate_event_sequence([self._ev("a", 0), self._ev("b", 0)])
        assert problems == []

    def test_sequence_no_orders_same_timestamp(self):
        assert validate_event_sequence(
            [self._ev("a", 0, seq=1), self._ev("b", 0, seq=2)]
        ) == []

    def test_sequence_no_out_of_order_detected(self):
        with pytest.raises(DataError, match="事件乱序"):
            validate_event_sequence([self._ev("a", 0, seq=2), self._ev("b", 0, seq=1)])

    def test_unordered_quality_reported(self):
        problems = validate_event_sequence(
            [self._ev("a", 0)], quality=SortQuality.UNORDERED
        )
        assert any("UNORDERED" in p for p in problems)

    def test_non_raising_mode_collects_problems(self):
        problems = validate_event_sequence(
            [self._ev("a", 0), self._ev("a", 1)],
            raise_on_duplicate=False, raise_on_out_of_order=False,
        )
        assert any("重复" in p for p in problems)


class TestQueryFilter:
    def test_symbol_filter(self):
        q = MarketDataQuery(symbols=frozenset({"600519"}))
        assert q.accepts(_daily())
        assert not q.accepts(_daily(symbol_id="000001"))

    def test_event_type_filter(self):
        q = MarketDataQuery(event_types=frozenset({EventType.TRADE_TICK}))
        assert not q.accepts(_daily())

    def test_trading_date_filter(self):
        q = MarketDataQuery(trading_dates=frozenset({20240103}))
        assert not q.accepts(_daily())

    def test_time_range_is_half_open(self):
        q = MarketDataQuery(
            start_timestamp=shanghai_dt(20240102, 15, 0),
            end_timestamp=shanghai_dt(20240102, 15, 1),
        )
        assert q.accepts(_daily())

    def test_inverted_range_rejected(self):
        with pytest.raises(DataError, match="倒挂"):
            MarketDataQuery(
                start_timestamp=shanghai_dt(20240102, 15, 1),
                end_timestamp=shanghai_dt(20240102, 15, 0),
            )


class TestManifest:
    def _mf(self, **kw):
        base = dict(
            source_id="s", source_version="v1", resolution=Resolution.DAILY,
            start_timestamp=shanghai_dt(20240102, 15, 0),
            end_timestamp=shanghai_dt(20240103, 15, 0),
        )
        base.update(kw)
        return MarketDataManifest(**base)

    def test_replayable_requires_snapshot_and_hash(self):
        assert not self._mf().replayable
        assert not self._mf(snapshot_id="x").replayable
        assert not self._mf(content_hash="y").replayable
        assert self._mf(snapshot_id="x", content_hash="y").replayable

    def test_inverted_range_rejected(self):
        with pytest.raises(DataError, match="早于"):
            self._mf(
                start_timestamp=shanghai_dt(20240103, 15, 0),
                end_timestamp=shanghai_dt(20240102, 15, 0),
            )


class TestCapabilities:
    def test_supports(self):
        caps = MarketDataCapabilities(resolutions=frozenset({Resolution.DAILY}))
        assert caps.supports(Resolution.DAILY)
        assert not caps.supports(Resolution.TICK)

    def test_default_no_order_book(self):
        assert MarketDataCapabilities().has_order_book is False


class TestDailyConvenience:
    def test_daily_envelope_available_at_close(self):
        ev = envelope_for_daily_bar(
            event_id="e", symbol_id="600519", exchange="sh", trading_date=20240102,
            payload=DailyBarPayload(open=1, high=1, low=1, close=1),
            source_id="s", source_version="v1",
        )
        assert ev.available_at == shanghai_dt(20240102, 15, 0)
        assert ev.resolution is Resolution.DAILY
        assert ev.is_bar

    def test_can_delay_availability_but_not_advance(self):
        later = shanghai_dt(20240102, 16, 0)
        ev = envelope_for_daily_bar(
            event_id="e", symbol_id="600519", exchange="sh", trading_date=20240102,
            payload=DailyBarPayload(open=1, high=1, low=1, close=1),
            source_id="s", source_version="v1", available_at=later,
        )
        assert ev.available_at == later


class TestResolution:
    def test_bar_classification(self):
        assert Resolution.DAILY.is_bar
        assert Resolution.MINUTE.is_bar
        assert Resolution.SECOND.is_bar
        assert not Resolution.TICK.is_bar
        assert not Resolution.ORDER_EVENT.is_bar
        assert not Resolution.ORDER_BOOK.is_bar


class TestStableHash:
    def test_dict_order_independent(self):
        assert stable_hash_of({"a": 1, "b": 2}) == stable_hash_of({"b": 2, "a": 1})

    def test_different_content_differs(self):
        assert stable_hash_of({"a": 1}) != stable_hash_of({"a": 2})