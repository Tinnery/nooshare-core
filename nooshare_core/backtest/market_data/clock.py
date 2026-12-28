"""统一模拟时钟与交易阶段（WP4 时间语义基础）。

日线、分钟、秒线与逐笔共用一个时间模型：所有盘中时间都是带时区的 timestamp，
统一按 Asia/Shanghai 解释。交易日（``trading_date``，YYYYMMDD 整数）与盘中
时间分开保存——把二者混成单一字段会在跨日、跨停牌与时区边界上产生歧义。

阶段的划分是**声明式**的，不假设仅有 OHLCV 就能还原集合竞价撮合：

| 阶段 | 区间（本地时间，左闭右开） |
|---|---|
| PRE_SESSION | 00:00:00 - 09:15:00 |
| PRE_OPEN | 09:15:00 - 09:25:00 （集合竞价申报） |
| OPEN_AUCTION | 09:25:00 - 09:30:00 （开盘竞价结果，连续竞价前） |
| CONTINUOUS_AM | 09:30:00 - 11:30:00 |
| LUNCH_BREAK | 11:30:00 - 13:00:00 |
| CONTINUOUS_PM | 13:00:00 - 14:57:00 |
| CLOSE_AUCTION | 14:57:00 - 15:00:00 |
| POST_CLOSE | 15:00:00 - 15:30:00 |
| DAY_END | 15:30:00 - 24:00:00 |

收盘后决策（日线路径）的可用时间锚点为 ``session_close``（15:00:00）。
``CLOSE_AUCTION`` 仅在有可靠时间数据时才有意义；日线 OHLC 不足以为其提供
撮合证据，任何执行模型都不得据此宣称还原了收盘集合竞价。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from enum import Enum
from zoneinfo import ZoneInfo

TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")


class ClockError(ValueError):
    """时间模型使用错误（naive timestamp、非法交易日等）。"""


class Session(str, Enum):
    """交易阶段。顺序即单日时间顺序。"""

    PRE_SESSION = "PRE_SESSION"
    PRE_OPEN = "PRE_OPEN"
    OPEN_AUCTION = "OPEN_AUCTION"
    CONTINUOUS_AM = "CONTINUOUS_AM"
    LUNCH_BREAK = "LUNCH_BREAK"
    CONTINUOUS_PM = "CONTINUOUS_PM"
    CLOSE_AUCTION = "CLOSE_AUCTION"
    POST_CLOSE = "POST_CLOSE"
    DAY_END = "DAY_END"


#: 连续竞价阶段——只有这些阶段存在真实盘中成交。
CONTINUOUS_PHASES = frozenset({Session.CONTINUOUS_AM, Session.CONTINUOUS_PM})


@dataclass(frozen=True)
class SessionWindow:
    """一个交易阶段的本地时间窗口，语义为左闭右开 ``[start, end)``。"""

    phase: Session
    start: time
    end: time

    def contains(self, local: time) -> bool:
        return self.start <= local < self.end


#: 沪深普通股票的交易阶段表（不含大宗、盘后固定价格等特殊通道）。
A_SHARE_SESSIONS: tuple[SessionWindow, ...] = (
    SessionWindow(Session.PRE_SESSION, time(0, 0), time(9, 15)),
    SessionWindow(Session.PRE_OPEN, time(9, 15), time(9, 25)),
    SessionWindow(Session.OPEN_AUCTION, time(9, 25), time(9, 30)),
    SessionWindow(Session.CONTINUOUS_AM, time(9, 30), time(11, 30)),
    SessionWindow(Session.LUNCH_BREAK, time(11, 30), time(13, 0)),
    SessionWindow(Session.CONTINUOUS_PM, time(13, 0), time(14, 57)),
    SessionWindow(Session.CLOSE_AUCTION, time(14, 57), time(15, 0)),
    SessionWindow(Session.POST_CLOSE, time(15, 0), time(15, 30)),
    SessionWindow(Session.DAY_END, time(15, 30), time.max),
)


def require_aware(ts: datetime, *, field: str = "timestamp") -> datetime:
    """要求 timestamp 带时区。

    拒绝 naive datetime：静默按本地时区解释会在跨主机、跨时区、容器与 CI 上
    产生不同的交易日归属，属于不可接受的隐性假设。
    """
    if not isinstance(ts, datetime):
        raise ClockError(f"{field} 必须是 datetime，得到 {type(ts).__name__}")
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ClockError(f"{field} 必须带时区（如 Asia/Shanghai），不接受 naive datetime：{ts!r}")
    return ts


def to_shanghai(ts: datetime) -> datetime:
    """转换为 Asia/Shanghai 时区的 aware datetime。"""
    return require_aware(ts).astimezone(TZ_SHANGHAI)


def shanghai_dt(
    trading_date: int, hour: int = 0, minute: int = 0, second: int = 0,
) -> datetime:
    """构造指定交易日的上海时间。"""
    y, m, d = date_parts(trading_date)
    return datetime(y, m, d, hour, minute, second, tzinfo=TZ_SHANGHAI)


def date_parts(trading_date: int) -> tuple[int, int, int]:
    """把 YYYYMMDD 整数拆为 (年, 月, 日)，并校验基本信息。"""
    if not isinstance(trading_date, int):
        raise ClockError(f"trading_date 必须是 YYYYMMDD 整数，得到 {trading_date!r}")
    if not 19000101 <= trading_date <= 29991231:
        raise ClockError(f"trading_date 超出合理范围：{trading_date}")
    s = f"{trading_date:08d}"
    y, m, d = int(s[0:4]), int(s[4:6]), int(s[6:8])
    if not 1 <= m <= 12 or not 1 <= d <= 31:
        raise ClockError(f"trading_date 非法：{trading_date}")
    return y, m, d


def trading_date_of(ts: datetime) -> int:
    """按 Asia/Shanghai 计算 timestamp 所属交易日（YYYYMMDD）。"""
    local = to_shanghai(ts)
    return local.year * 10000 + local.month * 100 + local.day


def phase_at(ts: datetime) -> Session:
    """返回 timestamp 所属的交易阶段。"""
    local = to_shanghai(ts).timetz().replace(tzinfo=None)
    for window in A_SHARE_SESSIONS:
        if window.contains(local):
            return window.phase
    # time.max 精确等于 DAY_END 上界时（microsecond=999999）仍归入 DAY_END。
    return Session.DAY_END


def session_open(trading_date: int) -> datetime:
    """连续竞价开始时间（09:30:00 Asia/Shanghai）。"""
    return shanghai_dt(trading_date, 9, 30)


def session_close(trading_date: int) -> datetime:
    """收盘时间（15:00:00 Asia/Shanghai）。日线收盘决策的可用时间锚点。"""
    return shanghai_dt(trading_date, 15, 0)


def is_continuous_trading(ts: datetime) -> bool:
    """是否处于连续竞价（存在真实盘中成交）阶段。"""
    return phase_at(ts) in CONTINUOUS_PHASES


def is_after_close(ts: datetime) -> bool:
    """是否已过收盘（收盘后决策因此可视为已知）。"""
    local = to_shanghai(ts)
    return local.timetz().replace(tzinfo=None) >= time(15, 0)