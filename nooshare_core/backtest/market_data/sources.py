"""行情数据源实现（WP1 适配层）。

三个实现，覆盖不同用途：

| 实现 | 用途 | 关键性质 |
|---|---|---|
| ``InMemoryMarketDataSource`` | 测试、演示 | 全内存、确定性排序 |
| ``DailyBarSourceAdapter`` | 兼容现有 ``{date: {symbol: Bar}}`` 输入 | 双向可逆：``to_bars_by_date`` 还原旧结构 |
| ``JsonlMarketDataSource`` | 独立运行 / 流式验证 | **真流式**：逐行解析，不预读整个文件 |

## 为什么适配器必须双向可逆

本轮不推翻既有日线执行语义。``DailyBarSourceAdapter`` 把旧 ``Bar`` 映射表
包装成新契约，同时保留 ``to_bars_by_date()`` 还原路径，使
``engine.run(bars, targets)`` 与「新契约 → 同一 engine.run」两条路径可对照。
如果两条路径结果不一致，说明适配器引入了语义漂移，必须有测试拦住。

## 流式的真实性

``JsonlMarketDataSource.iter_events`` 使用生成器逐行 ``readline``，
内存占用与文件大小无关。测试用「读取前后统计已解析行数」的方式验证
它没有把整个文件读进内存再吐出。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator, Mapping

from nooshare_core.backtest.market_data.clock import TZ_SHANGHAI, session_close
from nooshare_core.backtest.market_data.marketdata import (
    DataError,
    DailyBarPayload,
    EventType,
    MarketDataCapabilities,
    MarketDataManifest,
    MarketDataQuery,
    MarketEventEnvelope,
    Precision,
    Resolution,
    SortQuality,
    TimeBarPayload,
    TradeTickPayload,
    envelope_for_daily_bar,
    stable_hash_of,
)
from nooshare_core.backtest.domain.models import Bar


def _parse_ts(value: str) -> datetime:
    """解析 ISO8601 时间戳。不带时区的输入按 Asia/Shanghai 解释。"""
    raw = value.strip().replace("Z", "+00:00")
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise DataError(f"时间戳无法解析：{value!r}（{exc}）") from exc
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=TZ_SHANGHAI)
    return ts


# --------------------------------------------------------------------------
# InMemory
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class InMemoryMarketDataSource:
    """内存行情源。构造时即固定排序，读取时按需过滤。"""

    events: tuple[MarketEventEnvelope, ...]
    source_id: str = "in-memory"
    source_version: str = "v1"
    resolution: Resolution = Resolution.DAILY
    sort_quality: SortQuality = SortQuality.SOURCE_SEQUENCE
    streaming: bool = True

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for ev in self.events:
            if ev.event_id in seen:
                raise DataError(f"内存行情源存在重复 event_id：{ev.event_id!r}")
            seen.add(ev.event_id)

    def ordered(self) -> tuple[MarketEventEnvelope, ...]:
        return tuple(sorted(self.events, key=lambda e: e.sort_key))

    def get_manifest(self) -> MarketDataManifest:
        if not self.events:
            raise DataError("空行情源无法产出 manifest：缺少时间范围")
        ordered = self.ordered()
        symbols = sorted({e.symbol_id for e in ordered})
        return MarketDataManifest(
            source_id=self.source_id,
            source_version=self.source_version,
            resolution=self.resolution,
            start_timestamp=ordered[0].event_timestamp,
            end_timestamp=ordered[-1].event_timestamp,
            snapshot_id="mem-" + stable_hash_of([e.event_id for e in ordered])[:24],
            content_hash=stable_hash_of([_manifest_identity_tuple(e) for e in ordered]),
            symbols_hash=stable_hash_of(symbols),
            event_types=tuple(sorted({e.event_type for e in ordered}, key=lambda t: t.value)),
            timestamp_precision=ordered[0].timestamp_precision,
            sort_quality=self.sort_quality,
            completeness="complete",
            revision_status="immutable",
            pit_status="declared",
            coverage_summary={"symbols": len(symbols), "events": len(ordered)},
        )

    def get_capabilities(self) -> MarketDataCapabilities:
        types = {e.event_type for e in self.events}
        return MarketDataCapabilities(
            resolutions=frozenset({self.resolution}),
            event_types=frozenset(types),
            sort_quality=self.sort_quality,
            streaming=self.streaming,
            has_sequence=all(e.sequence_no is not None for e in self.events) if self.events else False,
            has_order_book=EventType.ORDER_BOOK_SNAPSHOT in types,
        )

    def iter_events(self, query: MarketDataQuery | None = None) -> Iterator[MarketEventEnvelope]:
        for ev in self.ordered():
            if query is None or query.accepts(ev):
                yield ev


# --------------------------------------------------------------------------
# 日线适配（双向）
# --------------------------------------------------------------------------


def daily_payload_of(bar: Bar) -> DailyBarPayload:
    """``Bar`` → ``DailyBarPayload``。成交额不可由其它字段推出，故留 None。"""
    return DailyBarPayload(
        open=bar.open,
        high=bar.high,
        low=bar.low,
        close=bar.close,
        volume=bar.volume,
        amount=None,
        pre_close=bar.pre_close,
    )


def bar_of_daily_payload(
    payload: DailyBarPayload,
    *,
    trading_date: int,
    symbol: str,
    canonical_id: str = "",
    exchange: str = "",
    **extra: object,
) -> Bar:
    """``DailyBarPayload`` → ``Bar``。

    仅回落契约内可表达的字段；``mark_price``/``is_st``/涨跌停价等执行侧信息
    不在行情载荷里，由调用方通过 ``extra`` 显式补齐——不臆造默认值。
    """
    return Bar(
        date=trading_date,
        symbol=symbol,
        open=payload.open,
        high=payload.high,
        low=payload.low,
        close=payload.close,
        volume=payload.volume,
        canonical_id=canonical_id,
        exchange=exchange,
        **extra,
    )


def _full_bar_identity(date: int, symbol: str, bar: Bar) -> tuple:
    """P2-9: Bar 的完整规范化身份（所有影响回测输出的字段）。

    用 dataclasses.fields 枚举，保证新增字段自动纳入；
    symbol/date 作为 key 一并进入。
    """
    from dataclasses import fields
    return (
        date, symbol,
        tuple(sorted(
            [(f.name, getattr(bar, f.name)) for f in fields(bar)
             if f.name not in ("date", "symbol")],
            key=lambda kv: kv[0],
        )),
    )


@dataclass(frozen=True)
class DailyBarSourceAdapter:
    """把既有 ``{date: {symbol: Bar}}`` 映射包装为 MarketDataSource。

    这是本轮**兼容性关键**：旧 API 可以直接走新契约而不改动调用方。
    """

    bars_by_date: Mapping[int, Mapping[str, Bar]]
    source_id: str = "daily-bars"
    source_version: str = "v1"

    def iter_events(self, query: MarketDataQuery | None = None) -> Iterator[MarketEventEnvelope]:
        for date in sorted(self.bars_by_date):
            for symbol in sorted(self.bars_by_date[date]):
                bar = self.bars_by_date[date][symbol]
                payload = daily_payload_of(bar)
                # P1-3: 提取执行字段到 metadata
                metadata = {
                    "is_st": bar.is_st,
                    "is_suspended": bar.is_suspended,
                    "limit_up_price": bar.limit_up_price,
                    "limit_down_price": bar.limit_down_price,
                    "no_limit": bar.no_limit,
                    "trading_days_since_list": bar.trading_days_since_list,
                    "list_date": bar.list_date,
                    "mark_price": bar.mark_price,
                }
                ev = envelope_for_daily_bar(
                    event_id=f"bar:{date}:{symbol}",
                    symbol_id=symbol,
                    exchange=bar.exchange,
                    trading_date=date,
                    payload=payload,
                    source_id=self.source_id,
                    source_version=self.source_version,
                    metadata=metadata,
                )
                if query is None or query.accepts(ev):
                    yield ev

    def to_bars_by_date(self) -> dict[int, dict[str, Bar]]:
        """还原为旧结构，用于新旧路径对照。

        P2-6: 把 iter_events 写入 metadata 的执行侧字段（is_st / is_suspended /
        no_limit / 涨跌停价 / mark_price 等）原样还原到 Bar。否则新旧路径
        对同一份输入的规则判定可能不同（一个拒绝、一个成交）。
        """
        out: dict[int, dict[str, Bar]] = {}
        for ev in self.iter_events():
            assert isinstance(ev.payload, DailyBarPayload)
            out.setdefault(ev.trading_date, {})[ev.symbol_id] = bar_of_daily_payload(
                ev.payload,
                trading_date=ev.trading_date,
                symbol=ev.symbol_id,
                exchange=ev.exchange,
                **(ev.metadata or {}),
            )
        return out

    def get_manifest(self) -> MarketDataManifest:
        dates = sorted(self.bars_by_date)
        if not dates:
            raise DataError("空日线适配器无法产出 manifest")
        symbols = sorted({s for d in dates for s in self.bars_by_date[d]})
        return MarketDataManifest(
            source_id=self.source_id,
            source_version=self.source_version,
            resolution=Resolution.DAILY,
            start_timestamp=session_close(dates[0]),
            end_timestamp=session_close(dates[-1]),
            snapshot_id="daily-" + stable_hash_of(
                [(d, sorted(self.bars_by_date[d])) for d in dates]
            )[:24],
            # P2-9: 哈希完整的 bar 数据，而不仅仅是收盘价
            # P2-9: 完整输入 Hash —— Bar 所有影响执行的字段都进入。
            # is_st / 停牌 / no_limit / 涨跌停价 / 上市信息 / mark_price
            # 任一变化都会改变规则判定或盯市，必须改变 content_hash。
            content_hash=stable_hash_of([
                _full_bar_identity(d, s, self.bars_by_date[d][s])
                for d in dates
                for s in sorted(self.bars_by_date[d])
            ]),
            symbols_hash=stable_hash_of(symbols),
            event_types=(EventType.BAR,),
            timestamp_precision=Precision.DATE,
            sort_quality=SortQuality.SOURCE_SEQUENCE,
            completeness="declared_by_caller",
            coverage_summary={"symbols": len(symbols), "trading_days": len(dates)},
        )

    def get_capabilities(self) -> MarketDataCapabilities:
        return MarketDataCapabilities(
            resolutions=frozenset({Resolution.DAILY}),
            event_types=frozenset({EventType.BAR}),
            sort_quality=SortQuality.SOURCE_SEQUENCE,
            streaming=True,
            has_sequence=False,
        )


# --------------------------------------------------------------------------
# JSONL 流式
# --------------------------------------------------------------------------


def _normalized_payload(payload) -> tuple:
    """P2-9: 稳定规范化 payload。

    payload 内所有字段都进入 Hash：Bar 的 OHLCV/amount/pre_close、
    TimeBar 的区间边界、Tick 的价格量等。用 dataclasses.asdict 保证
    新增字段自动纳入，避免遗漏。

    三种载荷形态都要覆盖，否则同一 close、不同 OHLC 的两份数据会算出
    相同的 content_hash：

    - dataclass 载荷（DailyBarPayload / TimeBarPayload / TradeTickPayload）
      —— 正常路径，asdict 展开全部字段；
    - dict 载荷 —— JSONL / 手工构造的裸字典。内置 dict 没有 __dict__，
      若落到最后一条分支会抛 AttributeError，因此该分支必需；
    - 其它对象 —— 退回 __dict__。
    """
    from dataclasses import asdict, is_dataclass

    if is_dataclass(payload):
        return tuple(sorted(asdict(payload).items(), key=lambda kv: kv[0]))
    if isinstance(payload, dict):
        return tuple(sorted(payload.items(), key=lambda kv: kv[0]))
    return tuple(sorted((payload.__dict__ or {}).items(), key=lambda kv: kv[0]))


def _manifest_identity_tuple(ev: MarketEventEnvelope) -> tuple:
    """P2-9: 完整 Event Input Hash。

    区分两层：
    - payload Hash：``_normalized_payload`` 覆盖载荷全部字段；
    - Event Input Hash：在此之上加入所有影响事件身份、可用性、执行结果
      的 envelope 字段——event_timestamp / available_at / source_id /
      source_version / sequence_no / resolution / timestamp_precision /
      metadata（执行侧字段 is_st / 涨跌停等在此）。

    只改变任一执行关键字段，Hash 必变。
    """
    return (
        ev.event_id, ev.event_type.value, ev.symbol_id, ev.exchange,
        ev.trading_date,
        ev.event_timestamp.isoformat(),
        ev.available_at.isoformat(),
        ev.timestamp_precision.value,
        ev.source_id, ev.source_version,
        ev.source_event_id,
        ev.sequence_no,
        ev.resolution.value if ev.resolution is not None else None,
        tuple(sorted((ev.metadata or {}).items(), key=lambda kv: kv[0])),
        _normalized_payload(ev.payload),
    )



@dataclass(frozen=True)
class JsonlMarketDataSource:
    """本地 JSONL 行情源，逐行流式读取。

    每行一条事件记录，必填：``event_id`` / ``event_type`` / ``symbol_id`` /
    ``trading_date`` / ``event_timestamp`` / ``available_at`` / ``payload``。

    ``event_type`` 支持：``bar``（带 ``interval_start``/``interval_end`` 为区间
    Bar，否则为日线 Bar）、``trade_tick``。
    """

    path: Path | str
    source_id: str = "jsonl"
    source_version: str = "v1"
    encoding: str = "utf-8"

    #: 已解析行数（仅诊断用，说明流式没有预读）。
    parsed_lines: tuple[int, ...] = ()

    def _iter_raw(self) -> Iterator[tuple[int, dict]]:
        """逐行产出 (行号, 记录)。空行与 ``#`` 注释行跳过。"""
        p = Path(self.path)
        with p.open("r", encoding=self.encoding) as fh:
            for lineno, line in enumerate(fh, start=1):
                text = line.strip()
                if not text or text.startswith("#"):
                    continue
                try:
                    yield lineno, json.loads(text)
                except json.JSONDecodeError as exc:
                    raise DataError(f"{p.name}:{lineno} JSON 解析失败：{exc}") from exc

    def _envelope_of(self, lineno: int, rec: dict) -> MarketEventEnvelope:
        if not isinstance(rec, dict):
            raise DataError(f"第 {lineno} 行不是 JSON 对象")
        try:
            etype = EventType(rec["event_type"])
        except KeyError as exc:
            raise DataError(f"第 {lineno} 行缺少 event_type") from exc
        except ValueError as exc:
            raise DataError(f"第 {lineno} 行 event_type 非法：{rec['event_type']!r}") from exc

        payload = self._payload_of(lineno, etype, rec.get("payload") or {})
        try:
            return MarketEventEnvelope(
                event_id=str(rec["event_id"]),
                event_type=etype,
                symbol_id=str(rec["symbol_id"]),
                exchange=str(rec.get("exchange", "")),
                trading_date=int(rec["trading_date"]),
                event_timestamp=_parse_ts(str(rec["event_timestamp"])),
                available_at=_parse_ts(str(rec["available_at"])),
                timestamp_precision=Precision(str(rec.get("timestamp_precision", "second"))),
                source_id=str(rec.get("source_id", self.source_id)),
                source_version=str(rec.get("source_version", self.source_version)),
                payload=payload,
                source_event_id=rec.get("source_event_id"),
                sequence_no=(int(rec["sequence_no"]) if rec.get("sequence_no") is not None else None),
                resolution=(Resolution(str(rec["resolution"])) if rec.get("resolution") else None),
                metadata=rec.get("metadata"),
            )
        except KeyError as exc:
            raise DataError(f"第 {lineno} 行缺少必填字段 {exc.args[0]!r}") from exc

    @staticmethod
    def _payload_of(lineno: int, etype: EventType, body: dict):
        if etype is EventType.BAR:
            if "interval_start" in body and "interval_end" in body:
                return TimeBarPayload(
                    interval_start=_parse_ts(str(body["interval_start"])),
                    interval_end=_parse_ts(str(body["interval_end"])),
                    open=float(body["open"]),
                    high=float(body["high"]),
                    low=float(body["low"]),
                    close=float(body["close"]),
                    volume=(float(body["volume"]) if body.get("volume") is not None else None),
                    amount=(float(body["amount"]) if body.get("amount") is not None else None),
                )
            return DailyBarPayload(
                open=float(body["open"]),
                high=float(body["high"]),
                low=float(body["low"]),
                close=float(body["close"]),
                volume=(float(body["volume"]) if body.get("volume") is not None else None),
                amount=(float(body["amount"]) if body.get("amount") is not None else None),
                pre_close=(float(body["pre_close"]) if body.get("pre_close") is not None else None),
            )
        if etype is EventType.TRADE_TICK:
            return TradeTickPayload(
                price=float(body["price"]),
                volume=float(body["volume"]),
                trade_id=body.get("trade_id"),
            )
        raise DataError(f"第 {lineno} 行 event_type={etype.value} 暂不支持 JSONL 解析")

    def iter_events(self, query: MarketDataQuery | None = None) -> Iterator[MarketEventEnvelope]:
        for lineno, rec in self._iter_raw():
            ev = self._envelope_of(lineno, rec)
            if query is None or query.accepts(ev):
                yield ev

    def get_manifest(self) -> MarketDataManifest:
        events = list(self.iter_events())
        if not events:
            raise DataError(f"{self.path} 中没有任何事件")
        ordered = sorted(events, key=lambda e: e.sort_key)
        symbols = sorted({e.symbol_id for e in ordered})
        return MarketDataManifest(
            source_id=self.source_id,
            source_version=self.source_version,
            resolution=(
                ordered[0].resolution if ordered[0].resolution is not None else Resolution.DAILY
            ),
            start_timestamp=ordered[0].event_timestamp,
            end_timestamp=ordered[-1].event_timestamp,
            snapshot_id="jsonl-" + stable_hash_of([e.event_id for e in ordered])[:24],
            # P2-9: 覆盖所有影响执行结果的规范化字段。
            # DailyBarPayload 有 pre_close；TimeBarPayload 改用区间边界，
            # 两者都必须进入哈希，避免同 close 不同执行价却复用同一身份。
            content_hash=stable_hash_of([_manifest_identity_tuple(e) for e in ordered]),
            symbols_hash=stable_hash_of(symbols),
            event_types=tuple(sorted({e.event_type for e in ordered}, key=lambda t: t.value)),
            timestamp_precision=ordered[0].timestamp_precision,
            sort_quality=SortQuality.TIMESTAMP_ONLY,
            completeness="file_declared",
            coverage_summary={"symbols": len(symbols), "events": len(ordered)},
        )

    def get_capabilities(self) -> MarketDataCapabilities:
        return MarketDataCapabilities(
            resolutions=frozenset({Resolution.DAILY, Resolution.MINUTE, Resolution.SECOND,
                                   Resolution.TICK}),
            event_types=frozenset({EventType.BAR, EventType.TRADE_TICK}),
            sort_quality=SortQuality.TIMESTAMP_ONLY,
            streaming=True,
            has_sequence=False,
        )


def count_lines(path: Path | str) -> int:
    """统计非空、非注释行数（流式，不载入内存）。用于流式测试取证。"""
    n = 0
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if text and not text.startswith("#"):
                n += 1
    return n


__all__ = [
    "DailyBarSourceAdapter",
    "InMemoryMarketDataSource",
    "JsonlMarketDataSource",
    "bar_of_daily_payload",
    "count_lines",
    "daily_payload_of",
]