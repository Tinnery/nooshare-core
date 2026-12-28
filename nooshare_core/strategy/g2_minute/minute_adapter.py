"""G2 Phase 4 — Minute Bar 适配器：market.intraday_bar 导出 CSV → 内核事件流。

输入：.runtime/g2-first-minute/mtf-reconciliation/minute_5d.csv
（36 标的 × 5 日 = 43,393 行，sha256 fc853009… 与 data_fingerprint.json 一致）。
不重复查库（任务书优先复用原则）。

过滤规则（time-chain.md §2 G2 冻结 + Amendment A-1/A-3 + 任务书尾桶豁免）：

- R1 丢弃：pre-09:25、09:26..09:29、午休 11:31..12:59、盘后 >15:00
  （盘后为 FILTERED_LEGAL_OUT_OF_SCOPE：合法固定价格交易段，超出 G2
  冻结 contract 范围，计数留痕而非定性脏数据）。
- R2 保留-常规：[09:30,11:30) ∪ [13:00,15:00) → interval=[t, t+1min)，COMPLETE。
- R3 保留-竞价：09:25 / 11:30 / 15:00 单点桶 → **升格 [m, m+1) 区间**
  （Phase 5 实测：TimeBarPayload 拒绝 interval_end<=interval_start，
  marketdata.py:185-189；零长桶在现行契约不可表达），metadata 标
  {"auction": "open|am_close|close"}。15:00 → [15:00,15:01)（任务书要求）；
  09:25/11:30 同理升格保留。选择「保留并升格」而非排除的理由：竞价桶是
  当日真实成交价，排除会丢失开盘/午收/收盘撮合参考；升格不虚构交易时段
  ——09:25 桶 available_at=09:26 ≤ 09:30 首决策，其 open/high/low/close
  全部是 09:25 时刻的真实撮合，无前视；15:00 桶 available_at=15:01 在
  决策网格（≤14:55）之后，无执行路径依赖它。
- PARTIAL 一律不生成（intraday.py:147-150 对 PARTIAL 是 raise 整 Run 崩）；
  completeness=UNKNOWN 同样禁用（Phase 5 G9-3 实测：内核不拦 UNKNOWN，
  蒙混会把未完成区间泄露给决策）→ 适配器输出的每个 payload 恒为 COMPLETE，
  无法确证完整的桶**直接不生成事件**并计数留痕。
- 尾桶豁免：stock 期望分钟集 E 见 params.expected_stock_minute_mins()；
  14:58/14:59 恒无数据是 A 股收盘集合竞价微结构事实，不是缺失；含该时段
  的上卷桶（5m[14:55,15:00)、15m[14:45,15:00)、30m[14:30,15:00)）按
  E∩桶区间 判 COMPLETE（rollup_is_complete()），不得标 PARTIAL。
- available_at = interval_end（frozen 协议假设，A-3 lead 裁决，无 lag）。
- 价格注入：`open/high/low/close`（元）列 → TimeBarPayload float；
  `*_raw4` 列仅作校验（|元×10000 − raw4| < 0.5，不一致 fail-closed）。
  Raw Open 执行价 = 分钟 Bar open（元）= interval_start 首笔成交价。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from nooshare_core.backtest.market_data.marketdata import (
    BarSemantics,
    Completeness,
    EventType,
    MarketEventEnvelope,
    Precision,
    Resolution,
    TimeBarPayload,
)

from .params import (
    AUCTION_LABELS,
    MINUTE_CSV,
    SOURCE_ID,
    SOURCE_VERSION,
    AdapterError,
    classify_label,
    expected_stock_minute_mins,
)

TZ_SH = timezone(timedelta(hours=8))  # Asia/Shanghai 固定偏移（无夏令时）

__all__ = [
    "MinuteBarRow",
    "AdapterStats",
    "load_minute_rows",
    "label_to_minutes",
    "build_envelopes",
    "rollup_is_complete",
    "expected_rollup_minutes",
]


@dataclass(frozen=True)
class MinuteBarRow:
    """一行分钟 Bar（元价 float + raw4 校验位 + 标签分钟数 + 处置分类）。"""

    symbol: str
    date: int                 # YYYYMMDD
    minute_of_day: int        # 标签 time 的 minutes-of-day（源语义：区间起点，左闭右开）
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float
    source_tick_count: int
    trade_count: int
    open_raw4: int
    disposition: str          # params.classify_label 结果


def label_to_minutes(label: str) -> int:
    """'09:30:00' / '09:30' → 570。"""
    parts = label.strip().split(":")
    if len(parts) < 2:
        raise AdapterError(f"时间标签不可解析: {label!r}")
    return int(parts[0]) * 60 + int(parts[1])


def _f(raw: str | None) -> float:
    if raw is None or raw.strip() == "" or raw.strip().upper() == "NAN":
        raise AdapterError("价格列缺失——fail-closed，不允许静默填充")
    return float(raw)


def _check_raw4(name: str, yuan: float, raw4: str) -> None:
    v = int(float(raw4))
    if abs(yuan * 10000 - v) > 0.5:
        raise AdapterError(
            f"raw4 校验失败：{name} 元列 {yuan} ×10000 ≠ raw4 {v}"
        )


def load_minute_rows(
    csv_path: str = MINUTE_CSV,
    *,
    symbols: Iterable[str] | None = None,
    dates: Iterable[int] | None = None,
) -> list[MinuteBarRow]:
    """读取导出 CSV → 结构化行。symbols/dates 为 None 表示不过滤。

    每行校验：OHLC 合法性（low<=open/close<=high 且 high>=low）、
    raw4 一致性。非法行 fail-closed 抛 AdapterError。
    """
    sym_set = set(symbols) if symbols is not None else None
    date_set = set(dates) if dates is not None else None
    rows: list[MinuteBarRow] = []
    with open(csv_path, newline="") as fh:
        for r in csv.DictReader(fh):
            date = int(r["date"])
            if date_set is not None and date not in date_set:
                continue
            symbol = r["symbol"]
            if sym_set is not None and symbol not in sym_set:
                continue
            o, h, low, c = _f(r["open"]), _f(r["high"]), _f(r["low"]), _f(r["close"])
            if not (h >= low and low <= o <= h and low <= c <= h):
                raise AdapterError(
                    f"非法 OHLC：{symbol} {date} {r['time']} "
                    f"o={o} h={h} l={low} c={c}"
                )
            for col in ("open", "high", "low", "close"):
                _check_raw4(col, _f(r[col]), r[f"{col}_raw4"])
            rows.append(MinuteBarRow(
                symbol=symbol, date=date,
                minute_of_day=label_to_minutes(r["time"]),
                open=o, high=h, low=low, close=c,
                volume=_f(r["volume"]), amount=_f(r["amount"]),
                source_tick_count=int(float(r.get("source_tick_count") or 0)),
                trade_count=int(float(r.get("trade_count") or 0)),
                open_raw4=int(float(r["open_raw4"])),
                disposition=classify_label(label_to_minutes(r["time"])),
            ))
    return rows


@dataclass
class AdapterStats:
    """适配器留痕计数（全部进 Dataset Manifest / Run disclosure）。"""

    input_rows: int = 0
    emitted_regular: int = 0
    emitted_auction: int = 0
    dropped_pre: int = 0
    dropped_lunch: int = 0
    dropped_after: int = 0        # FILTERED_LEGAL_OUT_OF_SCOPE（盘后固价段）
    dropped_tail: int = 0         # 14:58/14:59 若出现：期望集外，不生成
    dropped_zero_volume: int = 0  # 源零量桶不生成事件
    by_disposition: dict[str, int] = field(default_factory=dict)


def _exchange_of(symbol: str) -> str:
    ex = symbol[:2].lower()
    if ex not in ("sh", "sz"):
        raise AdapterError(
            f"symbol {symbol!r} 不在 G2 事件流允许的市场前缀内（sh/sz）；"
            f"bj 已在 universe 层剔除"
        )
    return ex


def build_envelopes(
    rows: Sequence[MinuteBarRow],
    *,
    source_id: str = SOURCE_ID,
    source_version: str = SOURCE_VERSION,
    stats: AdapterStats | None = None,
) -> list[MarketEventEnvelope]:
    """行 → MarketEventEnvelope(TimeBarPayload) 事件流。

    恒 COMPLETE；恒不生成 PARTIAL/UNKNOWN（G9 契约义务）。
    显式构造 MarketEventEnvelope（内核工厂 envelope_for_time_bar 不支持
    metadata 参数，竞价标记必须进 metadata）。
    event_id 确定性：tb:{date}:{symbol}:{HH}{MM}，与 Phase 5 fixture 命名族一致。
    """
    st = stats if stats is not None else AdapterStats()
    out: list[MarketEventEnvelope] = []
    for r in rows:
        st.input_rows += 1
        st.by_disposition[r.disposition] = (
            st.by_disposition.get(r.disposition, 0) + 1
        )
        if r.disposition == "drop_pre":
            st.dropped_pre += 1
            continue
        if r.disposition == "drop_lunch":
            st.dropped_lunch += 1
            continue
        if r.disposition == "drop_after":
            st.dropped_after += 1
            continue
        if r.disposition == "tail_exempt":
            st.dropped_tail += 1
            continue
        if r.volume <= 0:
            st.dropped_zero_volume += 1
            continue
        y, mo, d = r.date // 10000, r.date // 100 % 100, r.date % 100
        start = datetime(y, mo, d, r.minute_of_day // 60, r.minute_of_day % 60,
                         tzinfo=TZ_SH)
        end = start + timedelta(minutes=1)   # 右开；竞价单点同样升格 1 分钟区间
        payload = TimeBarPayload(
            interval_start=start,
            interval_end=end,
            open=r.open, high=r.high, low=r.low, close=r.close,
            volume=r.volume, amount=r.amount, num_trades=r.trade_count,
            completeness=Completeness.COMPLETE,
            semantics=BarSemantics.LEFT_CLOSED_RIGHT_OPEN,
        )
        metadata: dict[str, object] | None = None
        if r.disposition == "auction":
            st.emitted_auction += 1
            metadata = {
                "auction": AUCTION_LABELS[r.minute_of_day],
                "auction_note": (
                    "单点竞价桶升格 [m,m+1) 区间（契约拒绝零长；disclosure D-AUCTION）"
                ),
            }
        else:
            st.emitted_regular += 1
        hh, mm = divmod(r.minute_of_day, 60)
        out.append(MarketEventEnvelope(
            event_id=f"tb:{r.date}:{r.symbol}:{hh:02d}{mm:02d}",
            event_type=EventType.BAR,
            symbol_id=r.symbol,
            exchange=_exchange_of(r.symbol),
            trading_date=r.date,
            event_timestamp=end,        # 工厂同构：event_timestamp=interval_end
            available_at=end,           # 冻结假设 available_at=interval_end（无 lag）
            timestamp_precision=Precision.SECOND,
            source_id=source_id,
            source_version=source_version,
            payload=payload,
            resolution=Resolution.MINUTE,
            metadata=metadata,
        ))
    return out


def expected_rollup_minutes(bucket_start_mod: int, bucket_end_mod: int) -> set[int]:
    """上卷桶的期望分钟集 = E ∩ [start,end)。竞价单点不参与上卷（time-chain §2）。"""
    e = expected_stock_minute_mins()
    return {m for m in range(bucket_start_mod, bucket_end_mod) if m in e}


def rollup_is_complete(
    present_minutes: Iterable[int],
    bucket_start_mod: int,
    bucket_end_mod: int,
) -> bool:
    """上卷桶完整性（尾桶豁免的机械化实现）。

    COMPLETE ⇔ 期望集 E∩[start,end) ⊆ present。
    14:58/14:59 不在 E → 5m[14:55,15:00) 只要求 {14:55,14:56,14:57} 在场即
    COMPLETE，对 stock 不得标 PARTIAL（任务书硬约束；机械 240 桶检查会把
    5,331 只正常股票全判缺桶——data-auditor 实测）。
    """
    present = set(present_minutes)
    return expected_rollup_minutes(bucket_start_mod, bucket_end_mod).issubset(present)
