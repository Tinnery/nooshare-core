"""Host Market Input Adapter (P0) — build a DailyClock from PostgreSQL market data.

This is the Backtest-owned market input path. Strategy must NOT connect to
Marketdata directly (matrix.md §4): it obtains as-of context only through the
public Historical Runtime API below, which loads canonical bars here.

P0 reads the HFQ-adjusted daily bar product (``market.daily_bar_hfq``,
adjustment_method='HFQ') by default so moving-average research signals are not
distorted by splits/dividends (price-convention discipline per matrix.md §8.2).
Raw ``market.daily_bar`` is selectable for explicit raw-price work.
B0: research (HFQ) and execution/mark (Raw) are separate loads, carried on
separate clocks with their own provenance; the official Marketdata calendar
drives time instead of one inferred from a single listing bar series.
B1: every loaded clock carries a sealed provenance record; the loader is the
only production module allowed to mint ``loader``-domain seals.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.identity import ListingIdentity
from nooshare_core.backtest.historical_runtime.limit_rules import LimitRuleFact
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.warehouse.repositories.backtest.market_data import (
    read_daily_bar_rows,
    read_listing_identity_rows,
    read_limit_rule_rows,
    read_multi_bar_rows,
    read_trading_calendar_rows,
    read_trading_status_rows,
)
from nooshare_core.backtest.historical_runtime.provenance import issue_clock_seal
from nooshare_core.backtest.historical_runtime.universe import Universe

SOURCE_HFQ = "market.daily_bar_hfq"
SOURCE_RAW = "market.daily_bar"


class CalendarCoverageError(ValueError):
    """The requested trading-calendar coverage cannot be satisfied.

    Raised when a caller declares that its restored state needs trading-calendar
    coverage back to a given date and the Host cannot provide it from the
    official calendar. The Runtime must fail loudly instead of silently
    returning a calendar that starts later and produces a smaller
    ``trading_days_since`` count.
    """


def check_calendar_coverage(
    calendar: TradingCalendar,
    calendar_source: str,
    requested_start: date,
) -> None:
    """Require the loaded official calendar to cover ``requested_start``.

    The requested start is a market date (a previous decision/entry day), so
    the loaded calendar must be authoritative (``official``) and its first
    trading day must not be later than the requested date. A calendar whose
    coverage begins after the requirement — or a bar-derived fallback — cannot
    support the exact trading-day count; raise :class:`CalendarCoverageError`.
    """
    if calendar_source != "official":
        raise CalendarCoverageError(
            f"trading calendar coverage for {requested_start} requires the "
            f"official market.trading_calendar, got calendar_source="
            f"{calendar_source!r}"
        )
    first = calendar.trading_days[0] if calendar.trading_days else None
    if first is None:
        raise CalendarCoverageError(
            f"official trading calendar has no trading days covering {requested_start}"
        )
    if first > requested_start:
        raise CalendarCoverageError(
            f"official trading calendar coverage starts at {first}, after the "
            f"requested calendar start {requested_start}; the trading-day count "
            "from that date would be understated"
        )


def is_hfq_source(source_product: str) -> bool:
    """Whether a source product is the HFQ-adjusted research series."""
    return source_product == SOURCE_HFQ or source_product.endswith("_hfq")


def _sealed_clock(
    *,
    bars: list[Bar],
    calendar: TradingCalendar,
    source_product: str,
    calendar_source: str,
) -> DailyClock:
    """Build a clock and seal its provenance in one indivisible step."""
    store = DailyBarStore(bars=bars)
    seal = issue_clock_seal(
        source_product=source_product,
        calendar_source=calendar_source,
        bar_store=store,
        calendar=calendar,
        trust_domain="loader",
    )
    return DailyClock(
        calendar=calendar,
        bar_store=store,
        source_product=source_product,
        calendar_source=calendar_source,
        seal=seal,
    )


def load_daily_clock(
    db_url: str,
    listing_id: str,
    start_date: date,
    end_date: date,
    source_product: str = SOURCE_HFQ,
    *,
    calendar_start: date | None = None,
) -> DailyClock:
    """Load bars for one listing in [start, end] and build a sealed DailyClock.

    ``start_date`` is the Market Data Start (bars load from here). With
    ``calendar_start`` the official trading calendar is loaded over
    ``[min(start_date, calendar_start), end_date]`` — wider coverage for
    trading-day counting, while the bar store still starts at ``start_date``.
    """
    rows = read_daily_bar_rows(
        db_url, uuid.UUID(listing_id), source_product, start_date, end_date
    )

    bars = [
        Bar(
            listing_id=listing_id,
            trade_date=r[0],
            open=Decimal(r[1]),
            high=Decimal(r[2]),
            low=Decimal(r[3]),
            close=Decimal(r[4]),
            volume=int(r[5]) if r[5] is not None else 0,
        )
        for r in rows
    ]
    calendar_from = (
        min(start_date, calendar_start) if calendar_start is not None else start_date
    )
    calendar, calendar_source = _calendar_with_provenance(
        db_url,
        calendar_from,
        end_date,
        [b.trade_date for b in bars],
        require_official=calendar_start is not None,
    )
    if calendar_start is not None:
        check_calendar_coverage(calendar, calendar_source, calendar_start)
    return _sealed_clock(
        bars=bars,
        calendar=calendar,
        source_product=source_product,
        calendar_source=calendar_source,
    )


# --- P1: multi-security (universe) loading ---------------------------------

def load_trading_calendar(db_url: str, start_date: date, end_date: date) -> TradingCalendar:
    """Combined CN trading calendar (market.trading_calendar) for [start, end]."""
    rows = read_trading_calendar_rows(db_url, start_date, end_date)
    return TradingCalendar(trading_days=[r[0] for r in rows])


def _calendar_with_provenance(
    db_url: str,
    start_date: date,
    end_date: date,
    fallback_days: list[date],
    *,
    require_official: bool = False,
) -> tuple[TradingCalendar, str]:
    """Use the official calendar; if unavailable, record the fallback explicitly.

    With ``require_official`` the bar-derived fallback is not allowed: a
    calendar requirement means the caller relies on authoritative trading-day
    counting, so an unavailable or empty official calendar is a hard failure.
    """
    try:
        official = load_trading_calendar(db_url, start_date, end_date)
    except Exception as exc:
        # The Warehouse adapter translates driver failures into
        # MarketDataUnavailableError; catching any provider failure here keeps
        # the calendar contract fail-closed without importing a database driver.
        if require_official:
            raise CalendarCoverageError(
                f"official trading calendar unavailable for [{start_date}, {end_date}]: "
                f"{type(exc).__name__}"
            ) from None
        official = TradingCalendar([])
    if len(official) > 0:
        return official, "official"
    if require_official:
        raise CalendarCoverageError(
            f"official trading calendar has no trading days in [{start_date}, {end_date}]"
        )
    return TradingCalendar(fallback_days), "bars"


def load_multi_clock(
    db_url: str,
    universe: Universe,
    start_date: date,
    end_date: date,
    source_product: str = SOURCE_HFQ,
    *,
    calendar_start: date | None = None,
) -> DailyClock:
    """Load bars for a whole universe + the market trading calendar.

    The calendar drives time advancement; per-listing bar presence (gaps for
    suspended / not-yet-listed / delisted days) is what marks tradability, so a
    halted listing is never treated as a normal trading day.

    ``start_date`` is the Market Data Start (bars load from here). With
    ``calendar_start`` the official trading calendar is loaded over
    ``[min(start_date, calendar_start), end_date]`` — wider coverage for
    trading-day counting, while the bar store still starts at ``start_date``.
    """
    ids = [uuid.UUID(x) for x in universe.listing_ids]
    rows = read_multi_bar_rows(db_url, ids, source_product, start_date, end_date)

    bars = [
        Bar(
            listing_id=r[0],
            trade_date=r[1],
            open=Decimal(r[2]),
            high=Decimal(r[3]),
            low=Decimal(r[4]),
            close=Decimal(r[5]),
            volume=int(r[6]) if r[6] is not None else 0,
        )
        for r in rows
    ]
    calendar_from = (
        min(start_date, calendar_start) if calendar_start is not None else start_date
    )
    calendar, calendar_source = _calendar_with_provenance(
        db_url,
        calendar_from,
        end_date,
        [],
        require_official=calendar_start is not None,
    )
    if calendar_start is not None:
        check_calendar_coverage(calendar, calendar_source, calendar_start)
    return _sealed_clock(
        bars=bars,
        calendar=calendar,
        source_product=source_product,
        calendar_source=calendar_source,
    )


# --- B0: separate research and execution inputs -------------------------


def load_dual_market_clocks(
    db_url: str,
    listing_id: str,
    start_date: date,
    end_date: date,
) -> tuple[DailyClock, DailyClock]:
    """Load HFQ research bars and Raw execution bars as two distinct sealed clocks."""
    research = load_daily_clock(db_url, listing_id, start_date, end_date, SOURCE_HFQ)
    execution = load_daily_clock(db_url, listing_id, start_date, end_date, SOURCE_RAW)
    return research, execution


def load_dual_universe_clocks(
    db_url: str,
    universe: Universe,
    start_date: date,
    end_date: date,
) -> tuple[DailyClock, DailyClock]:
    """Load HFQ research bars and Raw execution bars for a whole universe."""
    research = load_multi_clock(db_url, universe, start_date, end_date, SOURCE_HFQ)
    execution = load_multi_clock(db_url, universe, start_date, end_date, SOURCE_RAW)
    return research, execution


# --- B1: listing identity and point-in-time ST status -----------------------


@dataclass(frozen=True)
class PgListingIdentities:
    """Marketdata-backed identity + ST risk intervals for a universe.

    Implements ``ListingIdentityResolver``. ST status is evaluated per day from
    ``market.listing_risk_status`` validity intervals (``effective_to`` is the
    LAST valid day, inclusive), never from the current status: a listing that is
    ST today may not have been ST on the execution day, and vice versa.
    """

    identities: dict[str, ListingIdentity]
    st_intervals: dict[str, tuple[tuple[date, date | None], ...]]

    def identity_for(self, listing_id: str) -> ListingIdentity | None:
        return self.identities.get(listing_id)

    def is_st_on(self, listing_id: str, day: date) -> bool:
        for start, end in self.st_intervals.get(listing_id, ()):
            if start <= day and (end is None or day <= end):
                return True
        return False


def load_listing_identities(
    db_url: str,
    listing_ids: Sequence[str],
    start_date: date,
    end_date: date,
) -> PgListingIdentities:
    """Load exchange identity and overlapping ST intervals for a universe."""
    ids = [uuid.UUID(x) for x in listing_ids]
    identity_rows, st_rows = read_listing_identity_rows(
        db_url, ids, start_date, end_date
    )

    identities = {
        row[0]: ListingIdentity(listing_id=row[0], exchange=row[1], symbol_code=row[2])
        for row in identity_rows
    }
    intervals: dict[str, list[tuple[date, date | None]]] = {}
    for listing_id, effective_from, effective_to in st_rows:
        intervals.setdefault(listing_id, []).append((effective_from, effective_to))
    return PgListingIdentities(
        identities=identities,
        st_intervals={k: tuple(v) for k, v in intervals.items()},
    )


# --- G2: trading suspension facts (market.listing_trading_status) ----------


@dataclass(frozen=True)
class PgTradingStatus:
    """Marketdata-backed suspension intervals for a universe.

    ``effective_to`` is the last suspended day, inclusive; NULL means still
    suspended. Normal trading is the absence of a covering interval. This is a
    fact source, not a tradability decision: the kernel records the flag and
    ``RuleSet`` rejects the order.
    """

    intervals: dict[str, tuple[tuple[date, date | None], ...]]

    def is_suspended_on(self, listing_id: str, day: date) -> bool:
        for start, end in self.intervals.get(listing_id, ()):
            if start <= day and (end is None or day <= end):
                return True
        return False


def load_trading_status(
    db_url: str,
    listing_ids: Sequence[str],
    start_date: date,
    end_date: date,
) -> PgTradingStatus:
    """Load suspension intervals overlapping ``[start, end]`` for the universe."""
    ids = [uuid.UUID(x) for x in listing_ids]
    rows = read_trading_status_rows(db_url, ids, start_date, end_date)
    intervals: dict[str, list[tuple[date, date | None]]] = {}
    for listing_id, effective_from, effective_to in rows:
        intervals.setdefault(listing_id, []).append((effective_from, effective_to))
    return PgTradingStatus(
        intervals={key: tuple(value) for key, value in intervals.items()}
    )


# --- B1/G1: price-limit PIT facts (market.listing_price_limit) --------------


@dataclass(frozen=True)
class PgLimitRules:
    """Marketdata-backed price-limit PIT intervals + listing dates for a universe.

    Implements ``LimitRuleFactsResolver``. The table's contract (warehouse ORM
    comment) drives the semantics here:

      * ``limit_applies=TRUE`` + ``limit_ratio`` (percent, verbatim) is a fact;
      * ``limit_applies=FALSE`` (ratio NULL) means the exchange applied NO price
        limit that day — a new listing's first trading days;
      * ``effective_to`` is the LAST valid day, inclusive; NULL = still in force;
      * **no covering interval is UNKNOWN**, reported as an empty tuple. This
        class never fills that gap from a board prefix.
    """

    intervals: dict[str, tuple[LimitRuleFact, ...]]
    list_dates: dict[str, date]

    def covering_rules(self, listing_id: str, day: date) -> tuple[LimitRuleFact, ...]:
        """PIT intervals covering ``day``; 0 = UNKNOWN, >1 = overlapping (defect)."""
        return tuple(f for f in self.intervals.get(listing_id, ()) if f.covers(day))

    def list_date_for(self, listing_id: str) -> date | None:
        return self.list_dates.get(listing_id)


def load_limit_rules(
    db_url: str,
    listing_ids: Sequence[str],
    start_date: date,
    end_date: date,
) -> PgLimitRules:
    """Load the price-limit intervals overlapping ``[start, end]`` plus list dates.

    Intervals are loaded once for the whole run window and resolved per
    execution day in memory: the window is bounded, and a per-day query would
    turn every decision day into a round trip.
    """
    ids = [uuid.UUID(x) for x in listing_ids]
    rows, listing_rows = read_limit_rule_rows(db_url, ids, start_date, end_date)

    intervals: dict[str, list[LimitRuleFact]] = {}
    for listing_id, effective_from, effective_to, applies, ratio in rows:
        intervals.setdefault(listing_id, []).append(
            LimitRuleFact(
                effective_from=effective_from,
                effective_to=effective_to,
                applies=bool(applies),
                ratio_percent=None if ratio is None else Decimal(str(ratio)),
            )
        )
    return PgLimitRules(
        intervals={k: tuple(v) for k, v in intervals.items()},
        list_dates={
            row[0]: row[1] for row in listing_rows if row[1] is not None
        },
    )
