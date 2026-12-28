"""Calendar coverage against PostgreSQL: Calendar Start is independent of Data Start.

Builds a synthetic market with identifiable 2099 dates (45 official trading
days, one closed weekday, one closed weekend day, one listing, raw/HFQ bars
from the first trading day with one suspended trading day) and removes the rows
again in teardown. A missing database fails under ``BACKTEST_REQUIRE_DB=1`` and
skips otherwise, never passes silently.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, timedelta

import psycopg
import pytest

from nooshare_core.backtest.historical_runtime import market_loader
from nooshare_core.backtest.historical_runtime.api import (
    SOURCE_HFQ,
    CalendarCoverageError,
    open_market_session,
    open_multi_market_session,
)
from nooshare_core.backtest.historical_runtime.universe import Universe


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.isoweekday() <= 5:
            days.append(current)
        current += timedelta(days=1)
    return days


_MONDAY = next(
    d
    for d in (date(2099, 3, 2) + timedelta(days=i) for i in range(7))
    if d.isoweekday() == 1
)
_WEEKDAYS = _weekdays(_MONDAY, 46)
CLOSED_WEEKDAY = _WEEKDAYS[9]  # stored is_trading_day = FALSE (market holiday)
CLOSED_WEEKEND = _MONDAY + timedelta(days=5)  # Saturday, stored closed
TRADING_DAYS = [d for d in _WEEKDAYS if d != CLOSED_WEEKDAY][:45]
DATA_START_INDEX = 5
SUSPENDED_INDEX = 15  # open trading day with no bar for the listing
DATA_START = TRADING_DAYS[DATA_START_INDEX]
SUSPENDED = TRADING_DAYS[SUSPENDED_INDEX]
END = TRADING_DAYS[44]
BAR_DAYS = [d for d in TRADING_DAYS if d != SUSPENDED]
CALENDAR_ROWS = [(d, True) for d in TRADING_DAYS] + [
    (CLOSED_WEEKDAY, False),
    (CLOSED_WEEKEND, False),
]


# Warehouse's real constraint (nooshare_core.warehouse/schema/market/identity.py):
# (exchange_code, symbol_code) is unique. Uniqueness is enforced by the
# database and handled with a savepoint retry — a 6-digit code derived from a
# UUID is only a starting point, never a uniqueness guarantee.
LISTING_SYMBOL_CONSTRAINT = "uq_listing_exchange_symbol"
_SYMBOL_SPACE = 1_000_000


def _insert_listing(conn: psycopg.Connection, listing_id: uuid.UUID, list_date) -> str:
    """Insert one listing and return its unique ``symbol_code``.

    Each attempt runs inside a savepoint. A collision with an existing listing
    raises ``UniqueViolation`` on ``uq_listing_exchange_symbol``; the savepoint
    is rolled back, the next candidate code is tried, and the outer transaction
    stays usable. Any other unique violation (or 50 collisions) is an error.
    """
    base = listing_id.int % _SYMBOL_SPACE
    for attempt in range(50):
        symbol_code = f"{(base + attempt * 7919) % _SYMBOL_SPACE:06d}"
        try:
            with conn.transaction():  # savepoint: only this INSERT is rolled back
                conn.execute(
                    "INSERT INTO market.listing "
                    "(listing_id, exchange_code, symbol_code, asset_class, list_date) "
                    "VALUES (%s, 'sh', %s, 'stock', %s)",
                    (listing_id, symbol_code, list_date),
                )
            return symbol_code
        except psycopg.errors.UniqueViolation as exc:
            if exc.diag.constraint_name != LISTING_SYMBOL_CONSTRAINT:
                raise
    raise RuntimeError(
        f"could not insert listing {listing_id}: no unused symbol_code found "
        f"after 50 attempts on {LISTING_SYMBOL_CONSTRAINT}"
    )


def _insert_calendar_rows(conn: psycopg.Connection, rows) -> set[date]:
    """Insert calendar rows, returning only the dates this call inserted.

    ``ON CONFLICT DO NOTHING`` leaves pre-existing rows (another session's, or a
    leftover) untouched; ``RETURNING`` reports exactly what was written so the
    teardown removes those and only those.
    """
    inserted: set[date] = set()
    for trade_date, is_trading_day in rows:
        row = conn.execute(
            "INSERT INTO market.trading_calendar (trade_date, is_trading_day) "
            "VALUES (%s, %s) ON CONFLICT (trade_date) DO NOTHING RETURNING trade_date",
            (trade_date, is_trading_day),
        ).fetchone()
        if row is not None:
            inserted.add(row[0])
    return inserted


@pytest.fixture
def market(require_database: str):
    db_url = require_database
    listing_id = uuid.uuid4()
    with psycopg.connect(db_url) as conn:
        _insert_listing(conn, listing_id, TRADING_DAYS[0])
        calendar_inserted = _insert_calendar_rows(conn, CALENDAR_ROWS)
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO market.daily_bar "
            "(listing_id, trade_date, open_price, high_price, low_price, "
            "close_price, volume_quantity, turnover_amount, prev_close_price) "
            "VALUES (%s, %s, '10', '11', '9', '10', 1000, 10000, NULL)",
            [(listing_id, d) for d in BAR_DAYS],
        )
        cur.executemany(
            "INSERT INTO market.daily_adjustment_factor "
            "(listing_id, trade_date, adjustment_method, adjustment_factor) "
            "VALUES (%s, %s, 'HFQ', '2')",
            [(listing_id, d) for d in BAR_DAYS],
        )
        cur.executemany(
            "INSERT INTO market.daily_bar_hfq "
            "(listing_id, trade_date, adjustment_method, open_price, high_price, "
            "low_price, close_price, volume_quantity, turnover_amount) "
            "VALUES (%s, %s, 'HFQ', '20', '22', '18', '20', 1000, 10000)",
            [(listing_id, d) for d in BAR_DAYS],
        )
        cur.close()
        conn.commit()
    try:
        yield db_url, str(listing_id)
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM market.daily_bar_hfq WHERE listing_id = %s", (listing_id,)
            )
            conn.execute(
                "DELETE FROM market.daily_adjustment_factor WHERE listing_id = %s",
                (listing_id,),
            )
            conn.execute(
                "DELETE FROM market.daily_bar WHERE listing_id = %s", (listing_id,)
            )
            conn.execute(
                "DELETE FROM market.listing WHERE listing_id = %s", (listing_id,)
            )
            conn.execute(
                "DELETE FROM market.trading_calendar WHERE trade_date = ANY(%s)",
                (sorted(calendar_inserted),),
            )
            conn.commit()


# --- the listing savepoint retry is deterministic, not luck ---------------------


def _listing_row(conn: psycopg.Connection, listing_id) -> tuple | None:
    return conn.execute(
        "SELECT exchange_code, symbol_code FROM market.listing WHERE listing_id = %s",
        (listing_id,),
    ).fetchone()


def test_insert_listing_retries_a_symbol_collision_inside_a_savepoint(require_database):
    """The first candidate ``symbol_code`` collides; only that INSERT rolls back.

    Everything runs in one transaction that is rolled back at the end, so the
    pre-existing colliding listing and the inserted one both disappear.
    """
    colliding_code = 424242
    assert (colliding_code + 7919) % _SYMBOL_SPACE == 432161  # the second candidate
    blocker = uuid.uuid4()
    target = uuid.UUID(int=colliding_code)  # target.int % 1_000_000 == first candidate
    assert target.int % _SYMBOL_SPACE == colliding_code
    with psycopg.connect(require_database) as conn:
        conn.execute(
            "INSERT INTO market.listing "
            "(listing_id, exchange_code, symbol_code, asset_class, list_date) "
            "VALUES (%s, 'sh', %s, 'stock', %s)",
            (blocker, f"{colliding_code:06d}", TRADING_DAYS[0]),
        )
        # The collision is real: the first candidate is already taken.
        with pytest.raises(psycopg.errors.UniqueViolation) as excinfo:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO market.listing "
                    "(listing_id, exchange_code, symbol_code, asset_class, list_date) "
                    "VALUES (%s, 'sh', %s, 'stock', %s)",
                    (target, f"{colliding_code:06d}", TRADING_DAYS[0]),
                )
        assert excinfo.value.diag.constraint_name == LISTING_SYMBOL_CONSTRAINT

        symbol_code = _insert_listing(conn, target, TRADING_DAYS[0])
        assert symbol_code == "432161"
        assert _listing_row(conn, target) == ("sh", "432161")
        # The blocker is untouched by the retry's rollback.
        assert _listing_row(conn, blocker) == ("sh", "424242")
        # The outer transaction stayed usable after the rolled-back savepoint:
        # a further statement in the same transaction sees every row written here.
        assert _insert_calendar_rows(conn, [(date(2099, 12, 31), False)]) == {
            date(2099, 12, 31)
        }
        assert conn.execute("SELECT count(*) FROM market.listing").fetchone()[0] >= 2
        conn.rollback()
    with psycopg.connect(require_database) as conn:
        assert _listing_row(conn, target) is None and _listing_row(conn, blocker) is None


def test_insert_listing_reraises_a_unique_violation_on_another_constraint(
    require_database,
):
    """A duplicate primary key is not a symbol collision and must surface as-is."""
    target = uuid.UUID(int=777_001)
    blocker_code = "880001"
    assert target.int % _SYMBOL_SPACE != int(blocker_code)  # symbol_code is free
    with psycopg.connect(require_database) as conn:
        conn.execute(
            "INSERT INTO market.listing "
            "(listing_id, exchange_code, symbol_code, asset_class, list_date) "
            "VALUES (%s, 'sh', %s, 'stock', %s)",
            (target, blocker_code, TRADING_DAYS[0]),
        )
        with pytest.raises(psycopg.errors.UniqueViolation) as excinfo:
            _insert_listing(conn, target, TRADING_DAYS[0])
        assert excinfo.value.diag.constraint_name != LISTING_SYMBOL_CONSTRAINT
        assert _listing_row(conn, target) == ("sh", blocker_code)  # unchanged
        conn.rollback()


def test_calendar_start_extends_the_official_calendar_not_market_data(market):
    db_url, listing_id = market
    session = open_multi_market_session(
        db_url,
        Universe.of([listing_id]),
        DATA_START,
        END,
        SOURCE_HFQ,
        calendar_start=TRADING_DAYS[0],
    )
    assert session.market_data_start_date == DATA_START
    assert session.calendar_start_date == TRADING_DAYS[0]
    assert session.calendar_end_date == END
    assert session.warmup_start_date == DATA_START
    assert session.output_start_date == DATA_START
    expected_days = [d for d in TRADING_DAYS if DATA_START <= d <= END]
    assert session.decision_days() == expected_days
    assert session.output_days() == expected_days

    expected_hash = hashlib.sha256(
        json.dumps([d.isoformat() for d in TRADING_DAYS], separators=(",", ":")).encode()
    ).hexdigest()
    assert session.calendar_evidence() == {
        "requested_calendar_start": TRADING_DAYS[0].isoformat(),
        "calendar_start_date": TRADING_DAYS[0].isoformat(),
        "calendar_end_date": END.isoformat(),
        "market_data_start_date": DATA_START.isoformat(),
        "market_data_end_date": END.isoformat(),
        "calendar_source": "official",
        "trading_day_count": len(TRADING_DAYS),
        "calendar_content_hash": expected_hash,
        "calendar_requirement_met": True,
    }


def test_trading_day_counts_follow_the_official_calendar_and_cooldown_boundaries(market):
    db_url, listing_id = market
    session = open_multi_market_session(
        db_url,
        Universe.of([listing_id]),
        DATA_START,
        END,
        SOURCE_HFQ,
        calendar_start=TRADING_DAYS[0],
    )
    contexts = {ctx.as_of_date: ctx for ctx in session}
    counts = {
        day: ctx.trading_days_since(TRADING_DAYS[0]) for day, ctx in contexts.items()
    }
    for day in contexts:
        assert counts[day] == TRADING_DAYS.index(day)

    # Closed weekday / weekend rows are not trading days; natural days are not
    # the unit (the span in calendar days is strictly larger than the count).
    assert (TRADING_DAYS[12] - TRADING_DAYS[0]).days > counts[TRADING_DAYS[12]]
    # cooldown = 21: day D+21 is still cooling, D+22 is eligible.
    assert counts[TRADING_DAYS[21]] == 21
    assert counts[TRADING_DAYS[22]] == 22
    assert counts[TRADING_DAYS[21]] <= 21 < counts[TRADING_DAYS[22]]
    # cooldown = 30: the same boundary shifted by nine trading days.
    assert counts[TRADING_DAYS[30]] == 30
    assert counts[TRADING_DAYS[31]] == 31
    assert counts[TRADING_DAYS[30]] <= 30 < counts[TRADING_DAYS[31]]

    # A suspended trading day produces no bar but still advances the count.
    suspended_context = contexts[SUSPENDED]
    assert suspended_context.is_tradable(listing_id) is False
    assert suspended_context.trading_days_since(TRADING_DAYS[0]) == SUSPENDED_INDEX


def test_split_resume_matches_continuous_cooldown_eligibility(market):
    db_url, listing_id = market
    universe = Universe.of([listing_id])
    split_start = TRADING_DAYS[DATA_START_INDEX]
    continuous = open_multi_market_session(
        db_url, universe, TRADING_DAYS[0], END, SOURCE_HFQ
    )
    resumed = open_multi_market_session(
        db_url,
        universe,
        split_start,
        END,
        SOURCE_HFQ,
        calendar_start=TRADING_DAYS[0],
    )
    legacy = open_multi_market_session(db_url, universe, split_start, END, SOURCE_HFQ)

    continuous_counts = {
        ctx.as_of_date: ctx.trading_days_since(TRADING_DAYS[0]) for ctx in continuous
    }
    resumed_counts = {
        ctx.as_of_date: ctx.trading_days_since(TRADING_DAYS[0]) for ctx in resumed
    }
    legacy_counts = {
        ctx.as_of_date: ctx.trading_days_since(TRADING_DAYS[0]) for ctx in legacy
    }

    assert resumed_counts == {
        day: count for day, count in continuous_counts.items() if day >= split_start
    }
    for cooldown in (21, 30):
        continuous_reentry = next(
            day for day, count in continuous_counts.items() if count > cooldown
        )
        resumed_reentry = next(
            day for day, count in resumed_counts.items() if count > cooldown
        )
        assert continuous_reentry == resumed_reentry
        assert continuous_reentry > split_start  # the split is inside the cooldown
        assert continuous_counts[continuous_reentry] == cooldown + 1

    # Without the calendar requirement the resumed calendar starts at the split
    # and the count is understated — this is the defect the requirement fixes.
    assert legacy_counts[split_start] == 1  # only the split day itself counts
    assert legacy_counts[TRADING_DAYS[22]] == 18  # not 22
    legacy_reentry = next(day for day, count in legacy_counts.items() if count > 21)
    assert legacy_reentry == TRADING_DAYS[26]  # not TRADING_DAYS[22]


def test_calendar_extension_never_exposes_market_data_before_its_start(market):
    db_url, listing_id = market
    session = open_multi_market_session(
        db_url,
        Universe.of([listing_id]),
        DATA_START,
        END,
        SOURCE_HFQ,
        calendar_start=TRADING_DAYS[0],
    )
    first = next(iter(session))
    assert first.as_of_date == DATA_START
    # Bars exist in the database from TRADING_DAYS[0]; only the Market Data
    # Start range is loaded and exposed.
    assert [b.trade_date for b in first.get_bars(listing_id)] == [DATA_START]
    assert [d for d, _ in first.get_close_series(listing_id)] == [DATA_START]
    fingerprint = session.input_fingerprint()
    assert fingerprint.date_range[0] == DATA_START
    assert fingerprint.row_count == len(
        [d for d in BAR_DAYS if DATA_START <= d <= END]
    )

    single = open_market_session(
        db_url,
        listing_id,
        DATA_START,
        END,
        SOURCE_HFQ,
        calendar_start=TRADING_DAYS[0],
    )
    first_single = next(iter(single))
    assert [b.trade_date for b in first_single.get_bars(listing_id)] == [DATA_START]
    assert first_single.trading_days_since(TRADING_DAYS[0]) == DATA_START_INDEX
    assert single.calendar_start_date == TRADING_DAYS[0]
    assert single.market_data_start_date == DATA_START


def test_calendar_coverage_shortfall_fails_loudly(market):
    db_url, listing_id = market
    universe = Universe.of([listing_id])
    too_early = TRADING_DAYS[0] - timedelta(days=30)
    with pytest.raises(CalendarCoverageError, match="coverage starts at"):
        open_multi_market_session(
            db_url, universe, DATA_START, END, SOURCE_HFQ, calendar_start=too_early
        )
    with pytest.raises(CalendarCoverageError, match="coverage starts at"):
        open_market_session(
            db_url, listing_id, DATA_START, END, SOURCE_HFQ, calendar_start=too_early
        )


def test_unavailable_official_calendar_fails_when_coverage_is_required(
    market, monkeypatch
):
    db_url, listing_id = market
    universe = Universe.of([listing_id])

    def broken(*_args, **_kwargs):
        raise psycopg.OperationalError("simulated calendar outage")

    monkeypatch.setattr(market_loader, "load_trading_calendar", broken)
    with pytest.raises(CalendarCoverageError, match="official trading calendar unavailable"):
        open_multi_market_session(
            db_url,
            universe,
            DATA_START,
            END,
            SOURCE_HFQ,
            calendar_start=TRADING_DAYS[0],
        )
    # Without a requirement the legacy bar-derived fallback still works.
    legacy_single = open_market_session(db_url, listing_id, DATA_START, END, SOURCE_HFQ)
    assert legacy_single.calendar_evidence()["calendar_source"] == "bars"
    assert legacy_single.calendar_evidence()["requested_calendar_start"] is None


def test_without_a_requirement_the_calendar_starts_at_market_data(market):
    db_url, listing_id = market
    session = open_multi_market_session(
        db_url, Universe.of([listing_id]), DATA_START, END, SOURCE_HFQ
    )
    assert session.calendar_start is None
    assert session.calendar_start_date == DATA_START
    evidence = session.calendar_evidence()
    assert evidence["requested_calendar_start"] is None
    assert evidence["calendar_requirement_met"] is None
    first = next(iter(session))
    # Legacy range only: the count sees the data-start day itself, not D+5.
    assert first.trading_days_since(TRADING_DAYS[0]) == 1
