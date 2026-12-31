"""P0 日线时钟

负责推进交易日，提供 As-of 视角的历史数据访问。
"""
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date

from .models import Bar
from .provenance import ProvenanceSeal


@dataclass
class TradingCalendar:
    """交易日历
    
    存储交易日序列，提供日期查询能力。
    """
    trading_days: list[date]
    
    def __post_init__(self):
        # 确保排序
        self.trading_days = sorted(set(self.trading_days))
    
    def __len__(self) -> int:
        return len(self.trading_days)
    
    def __contains__(self, d: date) -> bool:
        return d in self.trading_days
    
    def next_day(self, d: date) -> date | None:
        """返回 d 之后的下一个交易日"""
        for td in self.trading_days:
            if td > d:
                return td
        return None
    
    def prev_day(self, d: date) -> date | None:
        """返回 d 之前的上一个交易日"""
        for td in reversed(self.trading_days):
            if td < d:
                return td
        return None
    
    def days_between(self, start: date, end: date) -> list[date]:
        """返回 [start, end] 区间内的所有交易日"""
        return [td for td in self.trading_days if start <= td <= end]

    def days_between_count(self, start: date, end: date) -> int:
        """满足 start < d <= end 的交易日个数（start == end 时为 0）。

        「相隔多少个交易日」这类口径（冷却期、最大持有期、预热长度核对）一律
        用它，不要自己数 bar：停牌日不产生 bar，但仍然是交易日，按 bar 数会把
        冷却期算短。
        """
        return sum(1 for td in self.trading_days if start < td <= end)

    def shift_back(self, day: date, trading_days: int) -> date:
        """返回 day 之前第 trading_days 个交易日（day 自身不必是交易日）。

        历史不足时钳到日历中最早的交易日；日历中不存在早于 day 的交易日时返回
        day 自身（即「没有可用预热」）。两种情况都把不足暴露给调用方：调用方
        必须用 ``days_between_count(shift_back(day, n), day)`` 核对实际拿到的
        预热长度，不得假设它等于请求值。
        """
        if trading_days < 0:
            raise ValueError("trading_days must be >= 0")
        if trading_days == 0:
            return day
        earlier = [td for td in self.trading_days if td < day]
        if not earlier:
            return day
        if len(earlier) < trading_days:
            return earlier[0]
        return earlier[-trading_days]


class DailyBarStore:
    """日线数据存储
    
    提供只读的日线数据访问，支持 As-of 查询。
    """
    def __init__(self, bars: list[Bar]):
        # 按 (listing_id, trade_date) 索引
        self._data: dict[str, dict[date, Bar]] = {}
        for bar in bars:
            if bar.listing_id not in self._data:
                self._data[bar.listing_id] = {}
            self._data[bar.listing_id][bar.trade_date] = bar

    def iter_bars(self) -> Iterator[Bar]:
        """Yield bars in deterministic (listing_id, trade_date) order.

        The iterator avoids materializing a second multi-million-row list when
        consumers only need a streaming digest or a bounded scan.
        """
        for listing_id in sorted(self._data):
            by_date = self._data[listing_id]
            for trade_date in sorted(by_date):
                yield by_date[trade_date]

    def all_bars(self) -> list[Bar]:
        """All bars in deterministic (listing_id, trade_date) order."""
        return list(self.iter_bars())

    def get_bar(self, listing_id: str, trade_date: date) -> Bar | None:
        """获取指定日期的 Bar"""
        return self._data.get(listing_id, {}).get(trade_date)
    
    def get_bars_as_of(
        self, 
        listing_id: str, 
        as_of_date: date,
        lookback: int | None = None
    ) -> list[Bar]:
        """获取 as_of_date 及之前的所有 Bar（含当日）
        
        Args:
            listing_id: 证券代码
            as_of_date: 截止日期（含）
            lookback: 可选，最多返回多少条
        
        Returns:
            按日期升序排列的 Bar 列表
        """
        listing_data = self._data.get(listing_id, {})
        bars = [
            bar for bar_date, bar in listing_data.items()
            if bar_date <= as_of_date
        ]
        bars.sort(key=lambda b: b.trade_date)
        
        if lookback is not None and lookback > 0:
            bars = bars[-lookback:]
        
        return bars
    
    def get_close_series_as_of(
        self,
        listing_id: str,
        as_of_date: date,
        lookback: int | None = None
    ) -> list[tuple[date, float]]:
        """获取收盘价序列（日期, 收盘价）
        
        方便 Plugin 计算均线等技术指标。
        """
        bars = self.get_bars_as_of(listing_id, as_of_date, lookback)
        return [(bar.trade_date, float(bar.close)) for bar in bars]


@dataclass
class DailyClock:
    """日线时钟
    
    驱动回测按交易日推进。
    """
    calendar: TradingCalendar
    bar_store: DailyBarStore
    # B0: provenance is a property of the loaded data, not a caller-supplied label.
    # B1: these bare labels are kept for read-only API compatibility, but the
    # execution gate NEVER uses them as evidence -- it reads the sealed fields.
    source_product: str | None = None
    # official / bars / explicit — a bar-derived calendar is never authoritative.
    calendar_source: str = "unknown"
    # B1: unforgeable provenance. None means unprovenanced and is rejected by
    # the execution gate regardless of the bare labels above.
    seal: ProvenanceSeal | None = None
    
    def iter_days(
        self, 
        start: date, 
        end: date
    ) -> Iterator[date]:
        """迭代 [start, end] 区间内的所有交易日"""
        yield from self.calendar.days_between(start, end)
    
    def get_context_as_of(self, listing_id: str, as_of_date: date) -> "AsOfContext":
        """构建 as_of_date 收盘后的只读 Context"""
        return AsOfContext(
            listing_id=listing_id,
            as_of_date=as_of_date,
            _bar_store=self.bar_store,
            calendar=self.calendar,
        )


@dataclass(frozen=True)
class AsOfContext:
    """单标的 As-of 只读上下文（DecisionContext 的单标的实现）
    
    表示某个交易日收盘后可观察到的历史信息。Plugin 只能通过此 Context 获取
    数据，确保不会偷看未来。
    
    注意：_bar_store 是私有字段，Plugin 不得直接访问。数据访问一律走
    get_bars() / get_close_series() / get_current_bar()，且只接受本 Context
    自己的 listing_id：传入其他 listing 直接 ValueError，不静默换标的。
    """
    listing_id: str
    as_of_date: date
    _bar_store: DailyBarStore = field(repr=False)
    calendar: TradingCalendar

    @property
    def listing_ids(self) -> tuple[str, ...]:
        """本 Context 覆盖的证券集合（单标的实现恒为自身）。"""
        return (self.listing_id,)

    def _only_self(self, listing_id: str | None) -> str:
        if listing_id is None or listing_id == self.listing_id:
            return self.listing_id
        raise ValueError(
            f"AsOfContext only exposes {self.listing_id!r}, got {listing_id!r}"
        )

    def is_tradable(self, listing_id: str | None = None) -> bool:
        """当日有 bar 才算可交易；停牌 / 未上市 / 退市一律报不可交易。"""
        return (
            self._bar_store.get_bar(self._only_self(listing_id), self.as_of_date)
            is not None
        )

    def tradable_listings(self) -> list[str]:
        """本 Context 中当日实际可交易的证券（稳定次序）。"""
        return [self.listing_id] if self.is_tradable() else []

    def get_bars(
        self, listing_id: str | None = None, lookback: int | None = None
    ) -> list[Bar]:
        """获取截至 as_of_date 的 Bar 序列（含当日，日期升序）"""
        return self._bar_store.get_bars_as_of(
            self._only_self(listing_id), self.as_of_date, lookback
        )

    def get_close_series(
        self, listing_id: str | None = None, lookback: int | None = None
    ) -> list[tuple[date, float]]:
        """获取收盘价序列（日期, 收盘价）"""
        return self._bar_store.get_close_series_as_of(
            self._only_self(listing_id), self.as_of_date, lookback
        )

    def get_current_bar(self, listing_id: str | None = None) -> Bar | None:
        """获取 as_of_date 当日的 Bar（当日无 bar 返回 None，不伪造）"""
        return self._bar_store.get_bar(self._only_self(listing_id), self.as_of_date)

    def next_trading_day(self) -> date | None:
        """获取下一个交易日"""
        return self.calendar.next_day(self.as_of_date)

    def trading_days_since(self, day: date) -> int:
        """从 day（不含）到本决策日（含）之间的交易日个数。
        
        冷却期、最大持有期这类判定用它，不要用调用次数或 bar 数：日历口径在
        停牌日同样成立，按 bar 数会把间隔算短。
        """
        return self.calendar.days_between_count(day, self.as_of_date)
