"""统一多分辨率行情契约（WP1）。

本模块定义**数据契约**，不定义回测行为。核心是把不同分辨率的行情事实
表达为带统一外层元数据的事件，而不是把所有数据压进一个越来越复杂的
``Bar``：

| 类型 | 语义 | 是否 OHLCV |
|---|---|---|
| ``DailyBar`` | 一只证券一个交易日的 OHLCV | 是 |
| ``TimeBar`` | 固定时间区间的 OHLCV（1m / 1s / 任意区间） | 是 |
| ``TradeTick`` | 一笔真实市场成交 | 否 |
| ``OrderEvent`` | 一笔委托的申报 / 撤单 / 状态变化 | 否 |
| ``OrderBookSnapshot`` | 一个时点的盘口深度 | 否 |
| ``OrderBookDelta`` | 盘口增量变化 | 否 |

把逐笔成交或盘口增量抽象成 OHLCV 会永久丢失经济含义（成交方向、队列位置、
深度形状），因此它们是**不同的**事件类型，不是 ``Bar`` 的变体。

## 两个不可混淆的时间

- ``event_timestamp``：事件在市场实际发生的时间。
- ``available_at``：该事件在模拟中允许被策略或引擎消费的时间。

二者相等的场合很多（真实逐笔成交），但 Bar 必然是**晚于**其区间结束才可用：
一根 09:30-09:31 的分钟 Bar 只有到 09:31 才完整。若把 ``available_at`` 设为
区间起点，任何在该 Bar 内做出的决策都能看到它的 Close，构成前视偏差。

## 时间戳精度与排序

``SortQuality`` 显式声明数据的排序可信度。没有可靠序号时，同一时间戳内的
真实撮合顺序**未知**——契约必须保留这种不确定，而不是用字典序伪装成确定顺序。

## 可用时间不早于事件时间

``MarketEventEnvelope.__post_init__`` 强制 ``available_at >= event_timestamp``，
并强制 timestamp 带时区。前视偏差在数据进入引擎的第一步就被拒绝，而不是
依赖每个执行模型各自小心。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterator, Mapping, Protocol, Sequence, runtime_checkable

from nooshare_core.backtest.market_data.clock import ClockError, date_parts, require_aware, to_shanghai


class DataError(ValueError):
    """行情契约使用错误（时间倒挂、精度未知、载荷类型不匹配等）。"""


class Resolution(str, Enum):
    """数据分辨率。``TICK``/``ORDER_EVENT``/``ORDER_BOOK`` 不是 Bar 类数据。"""

    DAILY = "daily"
    MINUTE = "minute"
    SECOND = "second"
    TICK = "tick"
    ORDER_EVENT = "order_event"
    ORDER_BOOK = "order_book"

    @property
    def is_bar(self) -> bool:
        return self in (Resolution.DAILY, Resolution.MINUTE, Resolution.SECOND)


class EventType(str, Enum):
    """事件类型。与 ``Resolution`` 分开：分辨率描述采样粒度，类型描述经济含义。"""

    BAR = "bar"
    TRADE_TICK = "trade_tick"
    ORDER_EVENT = "order_event"
    ORDER_BOOK_SNAPSHOT = "order_book_snapshot"
    ORDER_BOOK_DELTA = "order_book_delta"


class Precision(str, Enum):
    """时间戳精度声明。"""

    DATE = "date"        # 仅日期，无盘中时间
    SECOND = "second"
    MILLISECOND = "millisecond"
    MICROSECOND = "microsecond"
    NANOSECOND = "nanosecond"


class SortQuality(str, Enum):
    """数据排序可信度——决定执行模型能否声称确定的事件顺序。"""

    EXCHANGE_SEQUENCE = "exchange_sequence"  # 有交易所可靠序号：顺序确定
    SOURCE_SEQUENCE = "source_sequence"      # 仅数据源序号：顺序在源内确定
    TIMESTAMP_ONLY = "timestamp_only"         # 仅时间戳：同戳内顺序未知
    UNORDERED = "unordered"                   # 无排序保证：必须显式排序后使用

    @property
    def deterministic_ties(self) -> bool:
        """同一时间戳内是否存在确定顺序。"""
        return self in (SortQuality.EXCHANGE_SEQUENCE, SortQuality.SOURCE_SEQUENCE)


class Completeness(str, Enum):
    """Bar 完整性。

    ``PARTIAL`` 的 Bar 不得作为已完成区间交给决策层——那等于把未来价格提前泄露。
    """

    COMPLETE = "complete"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class BarSemantics(str, Enum):
    """Bar 区间边界语义。A 股分钟 Bar 惯例为左闭右开。"""

    LEFT_CLOSED_RIGHT_OPEN = "[start, end)"
    LEFT_OPEN_RIGHT_CLOSED = "(start, end]"
    CLOSED = "[start, end]"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class OrderAction(str, Enum):
    """委托事件动作。与成交事件是**不同**的经济事实。"""

    SUBMIT = "submit"
    ACK = "ack"
    PARTIAL_CANCEL = "partial_cancel"
    CANCEL = "cancel"
    REJECT = "reject"
    EXPIRE = "expire"


# --------------------------------------------------------------------------
# 载荷：市场事件的经济内容
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DailyBarPayload:
    """一个交易日的 OHLCV。``amount`` 为成交额，``volume`` 为成交量（股/手见 source 声明）。"""

    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    amount: float | None = None
    pre_close: float | None = None
    num_trades: int | None = None


@dataclass(frozen=True)
class TimeBarPayload:
    """固定区间的 OHLCV。

    ``interval_start`` / ``interval_end`` 显式记录区间，``available_at`` 恒为
    ``interval_end``（或更晚）：完整 Bar 只在区间结束后才存在。
    盘中决策绝不能消费尚未完成区间的 High/Low/Close/Volume。
    """

    interval_start: datetime
    interval_end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    amount: float | None = None
    num_trades: int | None = None
    completeness: Completeness = Completeness.COMPLETE
    semantics: BarSemantics = BarSemantics.LEFT_CLOSED_RIGHT_OPEN

    def __post_init__(self) -> None:
        require_aware(self.interval_start, field="interval_start")
        require_aware(self.interval_end, field="interval_end")
        if self.interval_end <= self.interval_start:
            raise DataError(
                f"TimeBar 区间必须满足 interval_end > interval_start："
                f"{self.interval_start!r} -> {self.interval_end!r}"
            )
        if not self.high >= self.low:
            raise DataError(f"TimeBar high({self.high}) 低于 low({self.low})")
        if not (self.low <= self.open <= self.high):
            raise DataError(
                f"TimeBar open({self.open}) 不在 [{self.low}, {self.high}] 区间内"
            )
        if not (self.low <= self.close <= self.high):
            raise DataError(
                f"TimeBar close({self.close}) 不在 [{self.low}, {self.high}] 区间内"
            )

    @property
    def interval_seconds(self) -> float:
        return (self.interval_end - self.interval_start).total_seconds()


@dataclass(frozen=True)
class TradeTickPayload:
    """一笔真实市场成交。

    ``trade_id`` 为源侧成交编号（若有），用于去重与溯源；``side`` 为该笔成交的
    主动方方向，源未提供时为 ``None``——不得根据价格位置臆测主动方。
    """

    price: float
    volume: float
    side: Side | None = None
    trade_id: str | None = None
    trade_condition: str | None = None
    bid_order_id: str | None = None
    ask_order_id: str | None = None


@dataclass(frozen=True)
class OrderEventPayload:
    """委托事件（申报 / 确认 / 部分撤单 / 撤单 / 拒绝 / 过期）。"""

    order_id: str
    action: OrderAction
    side: Side
    price: float | None
    volume: float
    remaining_volume: float | None = None
    order_type: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class BookLevel:
    price: float
    volume: float
    order_count: int | None = None


@dataclass(frozen=True)
class OrderBookSnapshotPayload:
    """一个时点的盘口深度。``bids`` 按价格降序、``asks`` 按价格升序。"""

    bids: tuple[BookLevel, ...] = ()
    asks: tuple[BookLevel, ...] = ()
    last_price: float | None = None

    def __post_init__(self) -> None:
        prev = None
        for lvl in self.bids:
            if prev is not None and lvl.price > prev:
                raise DataError("OrderBookSnapshot bids 必须按价格降序")
            prev = lvl.price
        prev = None
        for lvl in self.asks:
            if prev is not None and lvl.price < prev:
                raise DataError("OrderBookSnapshot asks 必须按价格升序")
            prev = lvl.price

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None


@dataclass(frozen=True)
class OrderBookDeltaPayload:
    """盘口增量。``side`` 指明变动的是买方还是卖方。"""

    side: Side
    price: float
    volume_delta: float
    order_count_delta: int | None = None


BarPayload = DailyBarPayload | TimeBarPayload
MarketPayload = (
    DailyBarPayload | TimeBarPayload | TradeTickPayload
    | OrderEventPayload | OrderBookSnapshotPayload | OrderBookDeltaPayload
)


# --------------------------------------------------------------------------
# 外层信封
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketEventEnvelope:
    """所有市场事件的统一外层元数据。

    身份三件套（``source_id`` / ``source_version`` / ``event_id``）必须齐备：
    缺任一则无法证明事件来自哪个快照、哪个版本，重放与去重都失去依据。
    """

    event_id: str
    event_type: EventType
    symbol_id: str
    exchange: str
    trading_date: int

    event_timestamp: datetime
    available_at: datetime
    timestamp_precision: Precision

    source_id: str
    source_version: str

    payload: MarketPayload
    source_event_id: str | None = None
    sequence_no: int | None = None
    resolution: Resolution | None = None
    metadata: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.event_id:
            raise DataError("MarketEventEnvelope.event_id 不可为空：事件身份是去重与重放的依据")
        if not self.symbol_id:
            raise DataError("MarketEventEnvelope.symbol_id 不可为空")
        if not self.source_id:
            raise DataError("MarketEventEnvelope.source_id 不可为空：无来源身份则无法溯源")
        if not self.source_version:
            raise DataError(
                "MarketEventEnvelope.source_version 不可为空：无版本则不可判定快照同一性"
            )
        require_aware(self.event_timestamp, field="event_timestamp")
        require_aware(self.available_at, field="available_at")
        if self.available_at < self.event_timestamp:
            raise DataError(
                f"available_at 早于 event_timestamp，构成前视："
                f"{self.available_at!r} < {self.event_timestamp!r}"
            )
        date_parts(self.trading_date)
        expected = _PAYLOAD_EVENT_TYPES.get(type(self.payload))
        if expected is not None and expected is not self.event_type:
            raise DataError(
                f"载荷类型 {type(self.payload).__name__} 与 event_type={self.event_type.value} 不匹配"
            )
        if isinstance(self.payload, TimeBarPayload):
            if self.available_at < self.payload.interval_end:
                raise DataError(
                    f"TimeBar 的 available_at 早于区间结束，构成前视："
                    f"{self.available_at!r} < {self.payload.interval_end!r}"
                )

    @property
    def is_bar(self) -> bool:
        return isinstance(self.payload, (DailyBarPayload, TimeBarPayload))

    @property
    def sort_key(self) -> tuple:
        """确定性排序键：交易日 → 事件时间 → 序号 → 事件身份。

        没有序号时以 ``-1`` 占位，并靠 ``event_id`` 提供确定性 tiebreak；
        但这**不**意味着恢复了交易所真实顺序——那需要 ``SortQuality`` 支持。
        """
        seq = self.sequence_no if self.sequence_no is not None else -1
        return (self.trading_date, self.event_timestamp, seq, self.event_id)


_PAYLOAD_EVENT_TYPES: Mapping[type, EventType] = {
    DailyBarPayload: EventType.BAR,
    TimeBarPayload: EventType.BAR,
    TradeTickPayload: EventType.TRADE_TICK,
    OrderEventPayload: EventType.ORDER_EVENT,
    OrderBookSnapshotPayload: EventType.ORDER_BOOK_SNAPSHOT,
    OrderBookDeltaPayload: EventType.ORDER_BOOK_DELTA,
}


# --------------------------------------------------------------------------
# Manifest 与能力
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketDataManifest:
    """数据集的血缘与能力描述。

    缺少 ``snapshot_id`` 或 ``content_hash`` 时不得声称具备确定性重放能力：
    无法证明"上次跑的是这份数据"。
    """

    source_id: str
    source_version: str
    resolution: Resolution
    start_timestamp: datetime
    end_timestamp: datetime
    timezone: str = "Asia/Shanghai"
    snapshot_id: str | None = None
    content_hash: str | None = None
    symbols_hash: str | None = None
    event_types: tuple[EventType, ...] = ()
    timestamp_precision: Precision = Precision.DATE
    sort_quality: SortQuality = SortQuality.TIMESTAMP_ONLY
    completeness: str = "unknown"
    revision_status: str = "unknown"
    pit_status: str = "unknown"
    coverage_summary: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_aware(self.start_timestamp, field="start_timestamp")
        require_aware(self.end_timestamp, field="end_timestamp")
        if self.end_timestamp < self.start_timestamp:
            raise DataError("MarketDataManifest 的 end_timestamp 早于 start_timestamp")

    @property
    def replayable(self) -> bool:
        """是否具备确定性重放所需的身份信息。"""
        return bool(self.snapshot_id) and bool(self.content_hash)


@dataclass(frozen=True)
class MarketDataCapabilities:
    """数据源支持的能力。不支持的项必须显式 ``False``/缺席，不得静默降级。"""

    resolutions: frozenset[Resolution] = frozenset()
    event_types: frozenset[EventType] = frozenset()
    sort_quality: SortQuality = SortQuality.TIMESTAMP_ONLY
    streaming: bool = False
    has_sequence: bool = False
    has_order_book: bool = False
    notes: str = ""

    def supports(self, resolution: Resolution) -> bool:
        return resolution in self.resolutions


@dataclass(frozen=True)
class MarketDataQuery:
    """流式读取条件。空集合表示不限制。"""

    start_timestamp: datetime | None = None
    end_timestamp: datetime | None = None
    symbols: frozenset[str] = frozenset()
    event_types: frozenset[EventType] = frozenset()
    trading_dates: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        if self.start_timestamp is not None:
            require_aware(self.start_timestamp, field="start_timestamp")
        if self.end_timestamp is not None:
            require_aware(self.end_timestamp, field="end_timestamp")
        if (
            self.start_timestamp is not None
            and self.end_timestamp is not None
            and self.end_timestamp < self.start_timestamp
        ):
            raise DataError("MarketDataQuery 的时间范围倒挂")

    def accepts(self, env: MarketEventEnvelope) -> bool:
        if self.symbols and env.symbol_id not in self.symbols:
            return False
        if self.event_types and env.event_type not in self.event_types:
            return False
        if self.trading_dates and env.trading_date not in self.trading_dates:
            return False
        if self.start_timestamp is not None and env.event_timestamp < self.start_timestamp:
            return False
        if self.end_timestamp is not None and env.event_timestamp > self.end_timestamp:
            return False
        return True


@runtime_checkable
class MarketDataSource(Protocol):
    """统一行情读取接口。

    实现必须是**流式**的：不要求把全市场逐笔数据一次性载入内存，
    也不允许 ``iter_events`` 先读完整个文件再伪装成流式。
    """

    def get_manifest(self) -> MarketDataManifest: ...

    def get_capabilities(self) -> MarketDataCapabilities: ...

    def iter_events(self, query: MarketDataQuery | None = None) -> Iterator[MarketEventEnvelope]: ...


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def content_hash_of(hashes: Sequence[str]) -> str:
    """把有序子哈希折叠为单一内容哈希（确定性，不依赖 dict 顺序）。"""
    digest = hashlib.sha256()
    for h in hashes:
        digest.update(h.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def stable_hash_of(payload: object) -> str:
    """对象 → 稳定哈希。用于生成 content_hash / symbols_hash。"""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_event_sequence(
    events: Sequence[MarketEventEnvelope],
    *,
    quality: SortQuality = SortQuality.TIMESTAMP_ONLY,
    raise_on_duplicate: bool = True,
    raise_on_out_of_order: bool = True,
) -> list[str]:
    """校验事件流的重复与乱序，返回问题描述列表。

    重复以 ``event_id`` 判定（事件身份唯一性）；乱序以 ``sort_key`` 单调性判定。
    同一时间戳、无可靠序号时，只要 ``event_id`` 不同即视为合法（顺序不可判定），
    不因时间戳相同而报错。
    """
    problems: list[str] = []
    seen: dict[str, int] = {}
    prev_key: tuple | None = None
    for idx, env in enumerate(events):
        if env.event_id in seen:
            msg = (
                f"事件重复：event_id={env.event_id!r} 出现在位置 "
                f"{seen[env.event_id]} 与 {idx}"
            )
            if raise_on_duplicate:
                raise DataError(msg)
            problems.append(msg)
        else:
            seen[env.event_id] = idx

        key = env.sort_key
        if prev_key is not None and key < prev_key:
            msg = f"事件乱序：位置 {idx} 的排序键 {key} 小于前一个 {prev_key}"
            if raise_on_out_of_order:
                raise DataError(msg)
            problems.append(msg)
        prev_key = key

        if quality is SortQuality.UNORDERED:
            problems.append(
                "数据源声明 UNORDERED：调用方必须先显式排序，"
                "不得据此声称恢复了真实撮合顺序"
            )
    return problems


def envelope_for_daily_bar(
    *,
    event_id: str,
    symbol_id: str,
    exchange: str,
    trading_date: int,
    payload: DailyBarPayload,
    source_id: str,
    source_version: str,
    available_at: datetime | None = None,
    metadata: dict[str, Any] | None = None,
) -> MarketEventEnvelope:
    """把日线 Bar 包装为信封。

    日线数据没有盘中时间：``event_timestamp`` 取收盘时刻（15:00 Asia/Shanghai），
    ``available_at`` 默认同为收盘时刻——日线收盘价只有在收盘后才可知。
    """
    from nooshare_core.backtest.market_data.clock import session_close

    close_ts = session_close(trading_date)
    return MarketEventEnvelope(
        event_id=event_id,
        event_type=EventType.BAR,
        symbol_id=symbol_id,
        exchange=exchange,
        trading_date=trading_date,
        event_timestamp=close_ts,
        available_at=available_at or close_ts,
        timestamp_precision=Precision.DATE,
        source_id=source_id,
        source_version=source_version,
        payload=payload,
        resolution=Resolution.DAILY,
        metadata=metadata,
    )


def envelope_for_time_bar(
    *,
    event_id: str,
    symbol_id: str,
    exchange: str,
    payload: TimeBarPayload,
    source_id: str,
    source_version: str,
    sequence_no: int | None = None,
    available_at: datetime | None = None,
) -> MarketEventEnvelope:
    """把区间 Bar 包装为信封。

    ``available_at`` 默认取 ``interval_end``（完整 Bar 在区间结束后才存在）；
    显式传入更晚时间（如落库延迟）也被接受，但不得早于 ``interval_end``。
    """
    from nooshare_core.backtest.market_data.clock import trading_date_of

    end_local = to_shanghai(payload.interval_end)
    resolution = _resolution_for_interval(payload.interval_seconds)
    return MarketEventEnvelope(
        event_id=event_id,
        event_type=EventType.BAR,
        symbol_id=symbol_id,
        exchange=exchange,
        trading_date=trading_date_of(end_local),
        event_timestamp=end_local,
        available_at=available_at or end_local,
        timestamp_precision=Precision.SECOND,
        source_id=source_id,
        source_version=source_version,
        payload=payload,
        sequence_no=sequence_no,
        resolution=resolution,
    )


def _resolution_for_interval(seconds: float) -> Resolution:
    if seconds >= 86400:
        return Resolution.DAILY
    if seconds >= 60:
        return Resolution.MINUTE
    return Resolution.SECOND


def utc_now() -> datetime:
    """当前 UTC 时间（aware）。用于生成 run 时间戳，不参与回测判定。"""
    return datetime.now(timezone.utc)


__all__ = [
    "BarPayload",
    "BarSemantics",
    "BookLevel",
    "ClockError",
    "Completeness",
    "DataError",
    "DailyBarPayload",
    "EventType",
    "MarketDataCapabilities",
    "MarketDataManifest",
    "MarketDataQuery",
    "MarketDataSource",
    "MarketEventEnvelope",
    "MarketPayload",
    "OrderAction",
    "OrderBookDeltaPayload",
    "OrderBookSnapshotPayload",
    "OrderEventPayload",
    "Precision",
    "Resolution",
    "Side",
    "SortQuality",
    "TimeBarPayload",
    "TradeTickPayload",
    "content_hash_of",
    "envelope_for_daily_bar",
    "envelope_for_time_bar",
    "stable_hash_of",
    "utc_now",
    "validate_event_sequence",
]