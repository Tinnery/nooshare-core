"""Public Historical Runtime API — the Host's outward-facing call surface.

This is the ONLY entry point Strategy uses to obtain historical decision
context (matrix.md §4: "公开 Python Library API … 调用方不得通过启动 Backtest
CLI 子进程来复用运行时"). It is a plain Python API: no CLI, no HTTP, no Task
lifecycle. A session yields strictly as-of contexts over a date range and can
emit the five-field input fingerprint for the bars it delivered, so the caller
(Strategy) can freeze its StrategyRun input evidence.

P0 boundary (p0-scratch-design §1.2 边界1): the session is a simple "advance by
trading day, expose bars up to and including the decision day" mechanism. It is
NOT a point-in-time platform: no versioned time travel, no availability-evidence
framework, no historical-correction tracking.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.clock import AsOfContext, DailyClock
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.manifest import InputEvidenceFingerprint
from nooshare_core.backtest.historical_runtime.market_loader import (
    SOURCE_HFQ,
    SOURCE_RAW,
    CalendarCoverageError,
    load_daily_clock,
    load_dual_market_clocks,
    load_multi_clock,
    load_trading_calendar,
)
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe


def bar_canonical(bar) -> dict[str, object]:
    """Stable projection of a Bar for input-fingerprint hashing."""
    return {
        "listing_id": bar.listing_id,
        "trade_date": bar.trade_date.isoformat(),
        "open": str(Decimal(bar.open)),
        "high": str(Decimal(bar.high)),
        "low": str(Decimal(bar.low)),
        "close": str(Decimal(bar.close)),
        "volume": int(bar.volume),
    }


def _ordered_bars_content_hash(bars: Iterator[Bar]) -> str:
    """Hash an already ordered bar stream without a multi-million-row JSON blob."""
    digest = hashlib.sha256()
    digest.update(b"[")
    first = True
    for bar in bars:
        if not first:
            digest.update(b",")
        digest.update(
            json.dumps(
                bar_canonical(bar), sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        )
        first = False
    digest.update(b"]")
    return digest.hexdigest()


def bars_content_hash(bars) -> str:
    """SHA-256 over canonical bars; preserves the historic digest byte-for-byte."""
    ordered = sorted(bars, key=lambda b: (b.listing_id, b.trade_date))
    return _ordered_bars_content_hash(ordered)


def _fingerprint_source(clock: DailyClock) -> str:
    """Only the loaded data provenance is admissible; never trust a caller label."""
    return clock.source_product if clock.source_product is not None else "unknown"


def _resolve_warmup_start(db_url: str, start_date: date, warmup_days: int) -> date:
    """The first trading day to drive from, widened by ``warmup_days`` trading days.

    Resolved on the official calendar — the same source the loaded clock is
    sealed with — so warmup never starts on a non-trading day. When fewer than
    ``warmup_days`` trading days exist before ``start_date`` it clamps to the
    earliest available day: the achieved warmup is then shorter than requested,
    and the caller must verify it with
    ``session.trading_days_between(session.warmup_start_date, session.start_date)``
    instead of assuming the request was honoured.
    """
    if warmup_days <= 0:
        return start_date
    # Calendar-day padding wide enough to contain warmup_days trading days even
    # across the longest A-share holiday runs.
    padded_start = start_date - timedelta(days=warmup_days * 2 + 21)
    earlier = [
        day
        for day in load_trading_calendar(db_url, padded_start, start_date).trading_days
        if day < start_date
    ]
    if not earlier:
        return start_date
    return earlier[-warmup_days] if len(earlier) >= warmup_days else earlier[0]


def _calendar_content_hash(trading_days: list[date]) -> str | None:
    """Stable digest of the loaded trading-day list."""
    if not trading_days:
        return None
    canonical = json.dumps([d.isoformat() for d in trading_days], separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _session_calendar_evidence(
    *,
    clock: DailyClock,
    calendar_start: date | None,
    market_data_start: date,
    market_data_end: date,
) -> dict[str, object]:
    """Auditable record of the trading-calendar boundary a session used.

    The Market Data range and the Calendar coverage range are reported
    separately: a calendar extension is never a market-data warmup extension.
    """
    days = clock.calendar.trading_days
    return {
        "requested_calendar_start": (
            None if calendar_start is None else calendar_start.isoformat()
        ),
        "calendar_start_date": None if not days else days[0].isoformat(),
        "calendar_end_date": None if not days else days[-1].isoformat(),
        "market_data_start_date": market_data_start.isoformat(),
        "market_data_end_date": market_data_end.isoformat(),
        "calendar_source": clock.calendar_source,
        "trading_day_count": len(days),
        "calendar_content_hash": _calendar_content_hash(days),
        "calendar_requirement_met": True if calendar_start is not None else None,
    }


@dataclass
class HistoricalContextSession:
    """A bounded, ordered stream of as-of contexts for one listing.

    Iterating yields one ``AsOfContext`` per trading day in the DRIVEN range
    ``[warmup_start_date, end_date]``. Each context exposes only bars up to and
    including that day, so a Plugin driven from this session cannot see the
    future.

    ``warmup_days`` extends the driven range backwards without extending the
    OUTPUT range: ``output_start_date`` stays ``start_date``. Publishing only
    the signals dated inside the output window is the caller's job. The input
    fingerprint covers every bar the session actually delivered — warmup
    included — because input that was used but not fingerprinted cannot later be
    claimed as evidence.

    ``calendar_start`` is the caller's requested trading-calendar coverage
    start. The loaded calendar may reach back further than the market data
    (``data_start_date``); that wider calendar supports ``trading_days_since``
    counting only and never widens the driven range or exposes earlier bars.
    """

    clock: DailyClock
    listing_id: str
    start_date: date
    end_date: date
    source_product: str = "market.daily_bar"  # legacy label; ignored by fingerprint
    warmup_days: int = 0
    calendar_start: date | None = None
    data_start_date: date | None = None

    def __post_init__(self) -> None:
        if self.warmup_days < 0:
            raise ValueError("warmup_days must be >= 0")

    @property
    def output_start_date(self) -> date:
        """First day whose signals belong in the published output window."""
        return self.start_date

    @property
    def warmup_start_date(self) -> date:
        """First day the session drives from (== output start when warmup is 0).

        Bounded by the Market Data Start: a calendar loaded further back for
        trading-day counting never widens what is driven.
        """
        if self.warmup_days <= 0:
            return self.start_date
        if self.data_start_date is not None:
            return self.data_start_date
        return self.clock.calendar.shift_back(self.start_date, self.warmup_days)

    @property
    def market_data_start_date(self) -> date:
        """Market Data Start: first day bars were loaded from and driven over."""
        if self.data_start_date is not None:
            return self.data_start_date
        return self.warmup_start_date

    @property
    def calendar_start_date(self) -> date | None:
        """First trading day of the loaded calendar (may precede market data)."""
        days = self.clock.calendar.trading_days
        return days[0] if days else None

    @property
    def calendar_end_date(self) -> date | None:
        days = self.clock.calendar.trading_days
        return days[-1] if days else None

    def calendar_evidence(self) -> dict[str, object]:
        """Auditable record of this session's trading-calendar boundary."""
        return _session_calendar_evidence(
            clock=self.clock,
            calendar_start=self.calendar_start,
            market_data_start=self.market_data_start_date,
            market_data_end=self.end_date,
        )

    def trading_days_between(self, start: date, end: date) -> int:
        """Trading days in ``(start, end]`` on this session's calendar."""
        return self.clock.calendar.days_between_count(start, end)

    def __iter__(self) -> Iterator[AsOfContext]:
        for day in self.clock.iter_days(self.warmup_start_date, self.end_date):
            yield self.clock.get_context_as_of(self.listing_id, day)

    def decision_days(self) -> list[date]:
        """Every day driven, warmup included."""
        return list(self.clock.iter_days(self.warmup_start_date, self.end_date))

    def output_days(self) -> list[date]:
        """Days inside the published output window only."""
        return list(self.clock.iter_days(self.start_date, self.end_date))

    def delivered_bars(self) -> list:
        """All bars the clock holds for this listing up to ``end_date``."""
        return self.clock.bar_store.get_bars_as_of(self.listing_id, self.end_date)

    def input_fingerprint(self) -> InputEvidenceFingerprint:
        """Five-field fingerprint of the market input this session delivers.

        Covers ``[warmup_start_date, end_date]`` — exactly what was loaded and
        handed to contexts, warmup included.
        """
        first = self.warmup_start_date
        bars = [
            b for b in self.delivered_bars() if first <= b.trade_date <= self.end_date
        ]
        if not bars:
            raise ValueError(
                f"no bars for {self.listing_id} in [{first}, {self.end_date}]"
            )
        return InputEvidenceFingerprint(
            source_product=_fingerprint_source(self.clock),
            listing_id=self.listing_id,
            date_range=(bars[0].trade_date, bars[-1].trade_date),
            row_count=len(bars),
            content_hash=bars_content_hash(bars),
        )


def open_historical_session(
    clock: DailyClock,
    listing_id: str,
    start_date: date,
    end_date: date,
    source_product: str = "market.daily_bar",
    warmup_days: int = 0,
    calendar_start: date | None = None,
    data_start_date: date | None = None,
) -> HistoricalContextSession:
    """Open a Historical Context session (the public API entry point)."""
    return HistoricalContextSession(
        clock=clock,
        listing_id=listing_id,
        start_date=start_date,
        end_date=end_date,
        source_product=source_product,
        warmup_days=warmup_days,
        calendar_start=calendar_start,
        data_start_date=data_start_date,
    )


@dataclass
class MultiListingSession:
    """P1 public API: a cross-sectional session over a Universe.

    Iterating yields one ``CrossSectionContext`` per market trading day in the
    DRIVEN range ``[warmup_start_date, end_date]``. The calendar (not any single
    listing's bars) drives time, so a day where some/all universe listings are
    suspended is still a decision day — those listings simply report as not
    tradable, never as fabricated bars.

    ``warmup_days`` widens the driven range without widening the output range;
    the input fingerprint covers the widened range.

    ``calendar_start`` is the caller's requested trading-calendar coverage
    start. The loaded calendar may reach back further than the market data
    (``data_start_date``); that wider calendar supports ``trading_days_since``
    counting only and never widens the driven range or exposes earlier bars.
    """

    clock: DailyClock
    universe: Universe
    start_date: date
    end_date: date
    source_product: str = "market.daily_bar_hfq"  # legacy label; ignored by fingerprint
    warmup_days: int = 0
    calendar_start: date | None = None
    data_start_date: date | None = None

    def __post_init__(self) -> None:
        if self.warmup_days < 0:
            raise ValueError("warmup_days must be >= 0")

    @property
    def output_start_date(self) -> date:
        """First day whose signals belong in the published output window."""
        return self.start_date

    @property
    def warmup_start_date(self) -> date:
        """First day the session drives from (== output start when warmup is 0).

        Bounded by the Market Data Start: a calendar loaded further back for
        trading-day counting never widens what is driven.
        """
        if self.warmup_days <= 0:
            return self.start_date
        if self.data_start_date is not None:
            return self.data_start_date
        return self.clock.calendar.shift_back(self.start_date, self.warmup_days)

    @property
    def market_data_start_date(self) -> date:
        """Market Data Start: first day bars were loaded from and driven over."""
        if self.data_start_date is not None:
            return self.data_start_date
        return self.warmup_start_date

    @property
    def calendar_start_date(self) -> date | None:
        """First trading day of the loaded calendar (may precede market data)."""
        days = self.clock.calendar.trading_days
        return days[0] if days else None

    @property
    def calendar_end_date(self) -> date | None:
        days = self.clock.calendar.trading_days
        return days[-1] if days else None

    def calendar_evidence(self) -> dict[str, object]:
        """Auditable record of this session's trading-calendar boundary."""
        return _session_calendar_evidence(
            clock=self.clock,
            calendar_start=self.calendar_start,
            market_data_start=self.market_data_start_date,
            market_data_end=self.end_date,
        )

    def trading_days_between(self, start: date, end: date) -> int:
        """Trading days in ``(start, end]`` on this session's calendar."""
        return self.clock.calendar.days_between_count(start, end)

    def __iter__(self) -> Iterator[CrossSectionContext]:
        for day in self.clock.iter_days(self.warmup_start_date, self.end_date):
            yield CrossSectionContext(
                as_of_date=day,
                universe=self.universe,
                _bar_store=self.clock.bar_store,
                calendar=self.clock.calendar,
            )

    def decision_days(self) -> list[date]:
        """Every day driven, warmup included."""
        return list(self.clock.iter_days(self.warmup_start_date, self.end_date))

    def output_days(self) -> list[date]:
        """Days inside the published output window only."""
        return list(self.clock.iter_days(self.start_date, self.end_date))

    def input_fingerprint(self) -> InputEvidenceFingerprint:
        """Universe-scoped five-field fingerprint of the delivered market input.

        Covers ``[warmup_start_date, end_date]`` — every bar the session handed
        to a context, warmup included.
        """
        first = self.warmup_start_date
        row_count = 0
        first_date: date | None = None
        last_date: date | None = None

        universe_listing_ids = frozenset(self.universe.listing_ids)

        def scoped_bars() -> Iterator[Bar]:
            nonlocal row_count, first_date, last_date
            for bar in self.clock.bar_store.iter_bars():
                if (
                    bar.listing_id in universe_listing_ids
                    and first <= bar.trade_date <= self.end_date
                ):
                    row_count += 1
                    first_date = (
                        bar.trade_date if first_date is None
                        else min(first_date, bar.trade_date)
                    )
                    last_date = (
                        bar.trade_date if last_date is None
                        else max(last_date, bar.trade_date)
                    )
                    yield bar

        # DailyBarStore.iter_bars is already canonical by listing/date, so the
        # digest can be updated one Bar at a time without collecting millions of
        # rows, sorting them again, or constructing a giant JSON string.
        bars_hash = _ordered_bars_content_hash(scoped_bars())
        if row_count == 0 or first_date is None or last_date is None:
            raise ValueError(
                f"no bars for universe {self.universe.tag()} in "
                f"[{first}, {self.end_date}]"
            )
        combined = hashlib.sha256(
            (self.universe.content_hash() + bars_hash).encode("utf-8")
        ).hexdigest()
        return InputEvidenceFingerprint(
            source_product=_fingerprint_source(self.clock),
            listing_id=self.universe.tag(),
            date_range=(first_date, last_date),
            row_count=row_count,
            content_hash=combined,
        )


def open_multi_session(
    clock: DailyClock,
    universe: Universe,
    start_date: date,
    end_date: date,
    source_product: str = "market.daily_bar_hfq",
    warmup_days: int = 0,
    calendar_start: date | None = None,
    data_start_date: date | None = None,
) -> MultiListingSession:
    """Open a multi-listing Historical Context session (P1 public API)."""
    return MultiListingSession(
        clock=clock,
        universe=universe,
        start_date=start_date,
        end_date=end_date,
        source_product=source_product,
        warmup_days=warmup_days,
        calendar_start=calendar_start,
        data_start_date=data_start_date,
    )


@dataclass(frozen=True)
class DualMarketSession:
    """B0: separate HFQ research and Raw execution/mark sessions for one listing."""

    research_session: HistoricalContextSession
    execution_session: HistoricalContextSession

    def fingerprints(self) -> tuple[InputEvidenceFingerprint, InputEvidenceFingerprint]:
        """Execution fingerprint first, research second; each from its loaded data."""
        return (
            self.execution_session.input_fingerprint(),
            self.research_session.input_fingerprint(),
        )


# === Public Market Session API (for Strategy) ===
# These functions provide the public entry points for Strategy to obtain
# market-backed Historical Context sessions. Strategy must NOT import from
# market_loader directly (it is an internal Backtest adapter).

# Re-export source product constants for Strategy use
__all__ = [
    "SOURCE_HFQ",
    "SOURCE_RAW",
    "CalendarCoverageError",
    "DualMarketSession",
    "open_dual_market_session",
    "open_market_session",
    "open_multi_market_session",
]


def open_market_session(
    db_url: str,
    listing_id: str,
    start_date: date,
    end_date: date,
    source_product: str = SOURCE_HFQ,
    warmup_days: int = 0,
    calendar_start: date | None = None,
) -> HistoricalContextSession:
    """Open a market-backed Historical Context session for a single listing.

    This is the public API for Strategy to obtain real market data context.
    Loads daily bars from the database and wraps them in a session. With
    ``warmup_days > 0`` the load (and the drive) starts ``warmup_days`` trading
    days before ``start_date``, while ``output_start_date`` stays ``start_date``.

    ``calendar_start`` declares the earliest trading-calendar date the caller's
    restored state still needs (e.g. a previous ENTRY date used by a cooldown
    rule). The Host then loads the official calendar from at least that date,
    keeps the Market Data Start separate, validates the coverage and raises
    :class:`CalendarCoverageError` when it cannot be provided.
    """
    if calendar_start is not None and calendar_start > end_date:
        raise ValueError("calendar_start must not be after end_date")
    load_start = _resolve_warmup_start(db_url, start_date, warmup_days)
    clock = load_daily_clock(
        db_url,
        listing_id,
        load_start,
        end_date,
        source_product,
        calendar_start=calendar_start,
    )
    return HistoricalContextSession(
        clock=clock,
        listing_id=listing_id,
        start_date=start_date,
        end_date=end_date,
        source_product=source_product,
        warmup_days=warmup_days,
        calendar_start=calendar_start,
        data_start_date=load_start,
    )


def open_multi_market_session(
    db_url: str,
    universe: Universe,
    start_date: date,
    end_date: date,
    source_product: str = SOURCE_HFQ,
    warmup_days: int = 0,
    calendar_start: date | None = None,
) -> MultiListingSession:
    """Open a market-backed multi-listing Historical Context session.

    This is the public API for Strategy to obtain real market data context
    across a Universe of listings. ``warmup_days`` widens the load and the drive
    without widening the output window.

    ``calendar_start`` declares the earliest trading-calendar date the caller's
    restored state still needs (e.g. a previous ENTRY date used by a cooldown
    rule). The Host then loads the official calendar from at least that date,
    keeps the Market Data Start separate, validates the coverage and raises
    :class:`CalendarCoverageError` when it cannot be provided.
    """
    if calendar_start is not None and calendar_start > end_date:
        raise ValueError("calendar_start must not be after end_date")
    load_start = _resolve_warmup_start(db_url, start_date, warmup_days)
    clock = load_multi_clock(
        db_url,
        universe,
        load_start,
        end_date,
        source_product,
        calendar_start=calendar_start,
    )
    return MultiListingSession(
        clock=clock,
        universe=universe,
        start_date=start_date,
        end_date=end_date,
        source_product=source_product,
        warmup_days=warmup_days,
        calendar_start=calendar_start,
        data_start_date=load_start,
    )


def open_dual_market_session(
    db_url: str,
    listing_id: str,
    start_date: date,
    end_date: date,
) -> DualMarketSession:
    """Open HFQ research and Raw execution sessions over the same official calendar."""
    research_clock, execution_clock = load_dual_market_clocks(
        db_url, listing_id, start_date, end_date
    )
    return DualMarketSession(
        research_session=HistoricalContextSession(
            clock=research_clock,
            listing_id=listing_id,
            start_date=start_date,
            end_date=end_date,
            source_product=SOURCE_HFQ,
        ),
        execution_session=HistoricalContextSession(
            clock=execution_clock,
            listing_id=listing_id,
            start_date=start_date,
            end_date=end_date,
            source_product=SOURCE_RAW,
        ),
    )
