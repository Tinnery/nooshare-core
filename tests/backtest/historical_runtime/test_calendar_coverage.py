"""Calendar coverage boundary: Calendar Start is independent of Market Data Start.

No database here: these tests exercise the session-level boundary, the evidence
record and the pure coverage check with synthetic clocks. The database-backed
loader path (official ``market.trading_calendar`` query) is covered by
``tests/integration/test_calendar_coverage.py``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.api import (
    CalendarCoverageError,
    open_historical_session,
    open_market_session,
    open_multi_market_session,
    open_multi_session,
)
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.market_loader import check_calendar_coverage
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

LISTING = "000001.SZ"


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.isoweekday() <= 5:
            days.append(current)
        current += timedelta(days=1)
    return days


CAL_DAYS = _weekdays(date(2024, 1, 1), 11)  # D0 .. D10
DATA_START = CAL_DAYS[5]


def _extended_clock() -> DailyClock:
    """Official calendar D0..D10; bars only from D5 (Market Data Start)."""
    bars = [
        Bar(
            listing_id=LISTING,
            trade_date=day,
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("9"),
            close=Decimal("10"),
            volume=1000,
        )
        for day in CAL_DAYS[5:]
    ]
    return seal_test_clock(
        DailyClock(
            calendar=TradingCalendar(trading_days=list(CAL_DAYS)),
            bar_store=DailyBarStore(bars=bars),
            source_product="market.daily_bar_hfq",
            calendar_source="official",
        )
    )


# --- the pure coverage check -------------------------------------------------


def test_check_calendar_coverage_accepts_official_calendar_covering_the_date():
    calendar = TradingCalendar(trading_days=list(CAL_DAYS))
    check_calendar_coverage(calendar, "official", CAL_DAYS[0])
    check_calendar_coverage(calendar, "official", CAL_DAYS[4])


def test_check_calendar_coverage_rejects_calendar_starting_after_the_requirement():
    calendar = TradingCalendar(trading_days=list(CAL_DAYS[3:]))
    with pytest.raises(CalendarCoverageError, match="coverage starts at"):
        check_calendar_coverage(calendar, "official", CAL_DAYS[0])


def test_check_calendar_coverage_rejects_a_bar_derived_calendar():
    calendar = TradingCalendar(trading_days=list(CAL_DAYS))
    with pytest.raises(CalendarCoverageError, match="official market.trading_calendar"):
        check_calendar_coverage(calendar, "bars", CAL_DAYS[0])


def test_check_calendar_coverage_rejects_an_empty_calendar():
    with pytest.raises(CalendarCoverageError, match="no trading days"):
        check_calendar_coverage(TradingCalendar(trading_days=[]), "official", CAL_DAYS[0])


# --- session boundary --------------------------------------------------------


def test_calendar_extension_keeps_market_data_start_and_driven_range():
    clock = _extended_clock()
    universe = Universe.of([LISTING])
    session = open_multi_session(
        clock,
        universe,
        DATA_START,
        CAL_DAYS[-1],
        warmup_days=0,
        calendar_start=CAL_DAYS[0],
        data_start_date=DATA_START,
    )
    assert session.market_data_start_date == DATA_START
    assert session.calendar_start_date == CAL_DAYS[0]
    assert session.calendar_end_date == CAL_DAYS[-1]
    assert session.warmup_start_date == DATA_START
    assert session.output_start_date == DATA_START
    assert session.decision_days() == CAL_DAYS[5:]
    assert session.output_days() == CAL_DAYS[5:]

    contexts = list(session)
    assert contexts[0].as_of_date == DATA_START
    assert contexts[0].trading_days_since(CAL_DAYS[0]) == 5
    assert contexts[-1].trading_days_since(CAL_DAYS[0]) == 10
    # The wider calendar never exposes bars dated before the Market Data Start.
    assert [b.trade_date for b in contexts[0].get_bars(LISTING)] == [DATA_START]


def test_calendar_extension_does_not_widen_a_clamped_warmup_drive():
    """A warmup clamped at the data start stays clamped with a longer calendar."""
    clock = _extended_clock()
    session = open_historical_session(
        clock,
        LISTING,
        DATA_START,
        CAL_DAYS[-1],
        warmup_days=4,
        calendar_start=CAL_DAYS[0],
        data_start_date=CAL_DAYS[3],
    )
    # Shifting back 4 days over the 11-day calendar would reach CAL_DAYS[1];
    # the Market Data Start (CAL_DAYS[3]) bounds the driven range instead.
    assert session.market_data_start_date == CAL_DAYS[3]
    assert session.warmup_start_date == CAL_DAYS[3]
    assert session.decision_days() == CAL_DAYS[3:]
    assert session.output_days() == CAL_DAYS[5:]
    assert session.output_start_date == DATA_START


def test_calendar_evidence_records_both_boundaries_and_content_hash():
    clock = _extended_clock()
    session = open_multi_session(
        clock,
        Universe.of([LISTING]),
        DATA_START,
        CAL_DAYS[-1],
        calendar_start=CAL_DAYS[0],
        data_start_date=DATA_START,
    )
    expected_hash = hashlib.sha256(
        json.dumps([d.isoformat() for d in CAL_DAYS], separators=(",", ":")).encode()
    ).hexdigest()
    assert session.calendar_evidence() == {
        "requested_calendar_start": CAL_DAYS[0].isoformat(),
        "calendar_start_date": CAL_DAYS[0].isoformat(),
        "calendar_end_date": CAL_DAYS[-1].isoformat(),
        "market_data_start_date": DATA_START.isoformat(),
        "market_data_end_date": CAL_DAYS[-1].isoformat(),
        "calendar_source": "official",
        "trading_day_count": 11,
        "calendar_content_hash": expected_hash,
        "calendar_requirement_met": True,
    }


def test_calendar_evidence_without_requirement_reports_none():
    clock = _extended_clock()
    session = open_historical_session(clock, LISTING, DATA_START, CAL_DAYS[-1])
    evidence = session.calendar_evidence()
    assert evidence["requested_calendar_start"] is None
    assert evidence["calendar_requirement_met"] is None
    assert evidence["market_data_start_date"] == DATA_START.isoformat()
    assert session.market_data_start_date == DATA_START


@pytest.mark.parametrize("opener", ["single", "multi"])
def test_calendar_start_after_end_date_is_rejected_before_any_db_access(opener: str):
    late = CAL_DAYS[-1] + timedelta(days=1)
    if opener == "single":
        call = lambda: open_market_session(  # noqa: E731
            "postgresql://invalid/none",
            LISTING,
            DATA_START,
            CAL_DAYS[-1],
            calendar_start=late,
        )
    else:
        call = lambda: open_multi_market_session(  # noqa: E731
            "postgresql://invalid/none",
            Universe.of([LISTING]),
            DATA_START,
            CAL_DAYS[-1],
            calendar_start=late,
        )
    with pytest.raises(ValueError, match="calendar_start"):
        call()
