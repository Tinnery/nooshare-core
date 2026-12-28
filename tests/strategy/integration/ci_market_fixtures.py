"""Deterministic market fixtures for the non-skipping cross-repo integration job.

The chain test must not depend on whatever happens to be in a shared DEV
database, otherwise "green" only means "someone else's data was available".
These fixtures install a complete, hand-designed market slice into a disposable
database:

  * one listing with real Marketdata identity (exchange + symbol code), so the
    limit-rule resolver classifies the board instead of guessing;
  * an official trading calendar in which every weekday is a trading day,
    including one day whose bars are MISSING from both series — time must still
    advance on the official calendar, and the bar-less day must be reported as
    untradable instead of being skipped or filled from a later bar;
  * Raw and HFQ daily bars where HFQ is exactly 2x Raw, so any price-convention
    mix (filling at HFQ, marking at HFQ) is detectable;
  * a price path that produces a golden cross and then a death cross for a
    5/20 SMA after warm-up, so the chain has real ENTRY and EXIT signals.

Nothing here is random and nothing is read from the network.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

# Fixed identity: the same UUID on every run, so failures are comparable.
LISTING_ID = uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40")
EXCHANGE_CODE = "sh"
SYMBOL_CODE = "600004"
HFQ_FACTOR = 2

# Lifecycle cases, modelled on real ``nooshare_dev`` facts (2026-12-14):
#   * sh688717 listed 2024-01-03, mid-range for this fixture;
#   * sz000018 delisted 2020-01-06, inclusive -> valid_to_exclusive = +1 day;
#   * an ETF whose lifecycle dates are NULL because only stocks carry them.
# They have no bars or features, so the selection sequence is unchanged; they
# exist to prove membership boundaries, not to trade.
NEW_LISTING_ID = uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a42")
DELISTED_LISTING_ID = uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a43")
EXCLUDED_ETF_ID = uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a44")
NEW_LISTING_FROM = 10  # TRADING_DAYS index; a new listing enters mid-range
DELISTED_LAST_DAY = 20  # delist_date is inclusive; gone from index 21

# 61 weekdays from 2024-01-01. Every one is an official trading day; NO_BAR_DAY
# is a trading day whose bars are absent from both series (a suspension).
NO_BAR_DAY = date(2024, 2, 16)


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


ALL_WEEKDAYS = _weekdays(date(2024, 1, 1), 61)
TRADING_DAYS = ALL_WEEKDAYS                  # official calendar
BAR_DAYS = [d for d in ALL_WEEKDAYS if d != NO_BAR_DAY]   # days that actually have bars


def raw_close_series() -> list[float]:
    """Flat -> up -> down, so SMA5 crosses SMA20 up and later down.

    20 days at 10.0 (warm-up), 15 days rising to 17.0 (golden cross),
    15 days falling to 9.5 (death cross), then flat.
    """
    prices: list[float] = [10.0] * 20
    prices += [10.0 + (7.0 * (i + 1) / 15) for i in range(15)]
    prices += [17.0 - (7.5 * (i + 1) / 15) for i in range(15)]
    prices += [9.5] * 11
    return prices


def raw_bars() -> list[tuple[date, float, float, float, float, int]]:
    """(trade_date, open, high, low, close, volume) on every trading day."""
    closes = raw_close_series()
    bars: list[tuple[date, float, float, float, float, int]] = []
    for index, day in enumerate(BAR_DAYS):
        close = closes[index]
        previous = closes[index - 1] if index else close
        open_price = round((previous + close) / 2, 4)
        high = round(max(open_price, close) * 1.01, 4)
        low = round(min(open_price, close) * 0.99, 4)
        bars.append((day, open_price, high, low, close, 1_000_000))
    return bars


def install(conn) -> None:
    """Insert the fixture market slice (idempotent per disposable database)."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO market.listing (listing_id, exchange_code, symbol_code, asset_class, list_date)
        VALUES (%s, %s, %s, 'stock', %s)
        ON CONFLICT (listing_id) DO NOTHING
        """,
        (LISTING_ID, EXCHANGE_CODE, SYMBOL_CODE, TRADING_DAYS[0]),
    )
    cur.executemany(
        """
        INSERT INTO market.listing (
            listing_id, exchange_code, symbol_code, asset_class, list_date, delist_date
        ) VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (listing_id) DO NOTHING
        """,
        [
            (NEW_LISTING_ID, "sh", "688717", "stock", TRADING_DAYS[NEW_LISTING_FROM], None),
            (
                DELISTED_LISTING_ID,
                "sz",
                "000018",
                "stock",
                TRADING_DAYS[0],
                TRADING_DAYS[DELISTED_LAST_DAY],
            ),
            (EXCLUDED_ETF_ID, "sh", "510018", "etf", None, None),
        ],
    )
    # 涨跌停 PIT 事实。生产组合路径在默认 strict 策略下只认这张表：没有覆盖行的
    # security-day 会被判 LIMIT_RULE_MISSING 并拒单，所以 fixture 必须像生产一样
    # 提供规则事实，而不是靠 Backtest 用板块前缀猜一个带宽。
    cur.execute(
        """
        INSERT INTO market.listing_price_limit (
            listing_id, asset_class, effective_from, effective_to, limit_applies, limit_ratio
        ) VALUES (%s, 'stock', %s, NULL, TRUE, '10.0000')
        ON CONFLICT (listing_id, effective_from) DO NOTHING
        """,
        (LISTING_ID, date(2020, 1, 2)),
    )
    # Every weekday is an official trading day, including NO_BAR_DAY: the
    # calendar drives time, bar presence decides tradability.
    cur.executemany(
        """
        INSERT INTO market.trading_calendar (trade_date, is_trading_day)
        VALUES (%s, TRUE)
        ON CONFLICT (trade_date) DO NOTHING
        """,
        [(day,) for day in TRADING_DAYS],
    )

    bars = raw_bars()
    cur.executemany(
        """
        INSERT INTO market.daily_bar (
            listing_id, trade_date, open_price, high_price, low_price, close_price,
            volume_quantity, turnover_amount, prev_close_price
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (listing_id, trade_date) DO NOTHING
        """,
        [
            (
                LISTING_ID,
                day,
                str(open_price),
                str(high),
                str(low),
                str(close),
                volume,
                str(round(close * volume, 2)),
                None,
            )
            for day, open_price, high, low, close, volume in bars
        ],
    )
    # HFQ bars reference their adjustment factor; the fixture factor is exactly
    # HFQ_FACTOR, which is what makes an HFQ/Raw price mix detectable.
    cur.executemany(
        """
        INSERT INTO market.daily_adjustment_factor (
            listing_id, trade_date, adjustment_method, adjustment_factor
        ) VALUES (%s, %s, 'HFQ', %s)
        ON CONFLICT (listing_id, trade_date, adjustment_method) DO NOTHING
        """,
        [(LISTING_ID, day, str(HFQ_FACTOR)) for day, *_ in bars],
    )
    cur.executemany(
        """
        INSERT INTO market.daily_bar_hfq (
            listing_id, trade_date, adjustment_method, open_price, high_price,
            low_price, close_price, volume_quantity, turnover_amount
        ) VALUES (%s, %s, 'HFQ', %s, %s, %s, %s, %s, %s)
        ON CONFLICT (listing_id, trade_date) DO NOTHING
        """,
        [
            (
                LISTING_ID,
                day,
                str(open_price * HFQ_FACTOR),
                str(high * HFQ_FACTOR),
                str(low * HFQ_FACTOR),
                str(close * HFQ_FACTOR),
                volume,  # volume keeps raw semantics; HFQ never rescales it
                str(round(close * volume, 2)),
            )
            for day, open_price, high, low, close, volume in bars
        ],
    )
    cur.close()
    conn.commit()


__all__ = [
    "BAR_DAYS",
    "DELISTED_LAST_DAY",
    "DELISTED_LISTING_ID",
    "EXCHANGE_CODE",
    "EXCLUDED_ETF_ID",
    "HFQ_FACTOR",
    "LISTING_ID",
    "NEW_LISTING_FROM",
    "NEW_LISTING_ID",
    "NO_BAR_DAY",
    "SYMBOL_CODE",
    "TRADING_DAYS",
    "install",
    "raw_bars",
]
