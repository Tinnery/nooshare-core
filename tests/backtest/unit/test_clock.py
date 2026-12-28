"""WP4 统一时钟与交易阶段契约测试。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from nooshare_core.backtest.market_data.clock import (
    A_SHARE_SESSIONS,
    ClockError,
    Session,
    date_parts,
    is_after_close,
    is_continuous_trading,
    phase_at,
    require_aware,
    session_close,
    shanghai_dt,
    to_shanghai,
    trading_date_of,
)

TZ = timezone.utc


class TestAwareRequirement:
    def test_naive_datetime_rejected(self):
        with pytest.raises(ClockError, match="必须带时区"):
            require_aware(datetime(2024, 1, 2, 9, 30))

    def test_aware_datetime_accepted(self):
        ts = datetime(2024, 1, 2, 1, 30, tzinfo=TZ)  # 09:30 上海
        assert require_aware(ts) is ts

    def test_non_datetime_rejected(self):
        with pytest.raises(ClockError, match="必须是 datetime"):
            require_aware("2024-01-02 09:30")


class TestTradingDate:
    def test_utc_evening_is_next_shanghai_day(self):
        # UTC 2024-01-02 16:30 -> 上海 2024-01-03 00:30
        ts = datetime(2024, 1, 2, 16, 30, tzinfo=TZ)
        assert trading_date_of(ts) == 20240103

    def test_utc_midnight_is_same_shanghai_day(self):
        ts = datetime(2024, 1, 2, 0, 0, tzinfo=TZ)  # 上海 08:00
        assert trading_date_of(ts) == 20240102

    def test_conversion_to_shanghai(self):
        ts = datetime(2024, 1, 2, 1, 30, tzinfo=TZ)
        local = to_shanghai(ts)
        assert (local.hour, local.minute) == (9, 30)
        assert local.utcoffset().total_seconds() == 8 * 3600


class TestDateParts:
    @pytest.mark.parametrize("bad", ["20240102", 20240232, 20241301, 100, 0])
    def test_invalid_rejected(self, bad):
        with pytest.raises(ClockError):
            date_parts(bad)  # type: ignore[arg-type]

    def test_valid(self):
        assert date_parts(20240102) == (2024, 1, 2)


class TestSessionPhases:
    @pytest.mark.parametrize(
        "hour,minute,second,expected",
        [
            (8, 0, 0, Session.PRE_SESSION),
            (9, 14, 59, Session.PRE_SESSION),
            (9, 15, 0, Session.PRE_OPEN),
            (9, 24, 59, Session.PRE_OPEN),
            (9, 25, 0, Session.OPEN_AUCTION),
            (9, 29, 59, Session.OPEN_AUCTION),
            (9, 30, 0, Session.CONTINUOUS_AM),
            (11, 29, 59, Session.CONTINUOUS_AM),
            (11, 30, 0, Session.LUNCH_BREAK),
            (12, 59, 59, Session.LUNCH_BREAK),
            (13, 0, 0, Session.CONTINUOUS_PM),
            (14, 56, 59, Session.CONTINUOUS_PM),
            (14, 57, 0, Session.CLOSE_AUCTION),
            (14, 59, 59, Session.CLOSE_AUCTION),
            (15, 0, 0, Session.POST_CLOSE),
            (15, 29, 59, Session.POST_CLOSE),
            (15, 30, 0, Session.DAY_END),
            (23, 59, 59, Session.DAY_END),
        ],
    )
    def test_phase_boundaries_are_left_closed(self, hour, minute, second, expected):
        ts = shanghai_dt(20240102, hour, minute, second)
        assert phase_at(ts) is expected

    def test_windows_are_contiguous_and_ordered(self):
        """阶段表必须覆盖全天且不重叠——否则存在无归属时间。"""
        for prev, nxt in zip(A_SHARE_SESSIONS, A_SHARE_SESSIONS[1:]):
            assert prev.end == nxt.start, f"{prev.phase} 与 {nxt.phase} 之间存在空隙或重叠"

    def test_continuous_trading_only_am_pm(self):
        assert is_continuous_trading(shanghai_dt(20240102, 10, 0))
        assert is_continuous_trading(shanghai_dt(20240102, 14, 0))
        # 集合竞价与午休不是连续竞价
        assert not is_continuous_trading(shanghai_dt(20240102, 9, 26))
        assert not is_continuous_trading(shanghai_dt(20240102, 12, 0))
        assert not is_continuous_trading(shanghai_dt(20240102, 15, 1))


class TestSessionAnchors:
    def test_session_close_is_1500_shanghai(self):
        ts = session_close(20240102)
        assert (ts.hour, ts.minute, ts.second) == (15, 0, 0)
        assert ts.utcoffset().total_seconds() == 8 * 3600

    def test_is_after_close_boundary(self):
        assert not is_after_close(shanghai_dt(20240102, 14, 59, 59))
        assert is_after_close(shanghai_dt(20240102, 15, 0, 0))