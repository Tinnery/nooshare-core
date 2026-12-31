"""Deterministic feature fixtures for the cross-repo ZScore Top-N acceptance.

The chain must not read whatever happens to be in a shared DEV database, so this
module installs a hand-designed ``indicators.listing_zscore`` slice over three
listings, with values chosen so the expected selection sequence can be written
down by hand BEFORE the test runs:

    threshold 2.0, top_n 2, cooldown 21 trading days, 61-weekday calendar

    day index 0   (2024-01-01)  L1=3.0  L2=2.5  L3=1.0  -> L1, L2 selected
    day index 22  (2024-01-31)  L1=2.9  L2=2.9  L3=1.0  -> tie, listing_id wins
    day index 44  (2024-03-01)  L1=3.0  L2=NULL L3=1.0  -> only L1
    day index 45  (2024-03-04)  L1=3.0  L2=2.5  L3=1.0  -> L2 re-enters
    every other day                                     -> L1/L2 retained
    day index 34  (2024-02-16)  no bars, no features    -> suspension, not a hole

Every decision day publishes an explicit ranked selection snapshot; ENTRY/EXIT
events only record changes to that target. L1 and L2 enter on day 0. They are
retained on day 22 without a second ENTRY. L2's value is absent on 2024-03-01 —
a missing feature is missing, not 0.0 — so it leaves the target with an explicit
EXIT and re-enters on 2024-03-04. L3 is never selected because 1.0 < 2.0.
"""

from __future__ import annotations

import uuid
from datetime import date

from tests.strategy.integration import ci_market_fixtures as market

PERIOD = 20
ENTRY_THRESHOLD = 2.0
TOP_N = 2
COOLDOWN_DAYS = 21

LISTING_1 = uuid.UUID("11111111-1111-4111-8111-000000000001")
LISTING_2 = uuid.UUID("11111111-1111-4111-8111-000000000002")
LISTING_3 = uuid.UUID("11111111-1111-4111-8111-000000000003")
LISTINGS = (LISTING_1, LISTING_2, LISTING_3)

SYMBOLS = {LISTING_1: "600101", LISTING_2: "600102", LISTING_3: "600103"}

# Selection days, derived from the market fixture calendar so the expectation and
# the fixture cannot drift apart: cooldown 21 -> re-eligible at index 22.
SELECT_DAY_1 = market.TRADING_DAYS[0]
SELECT_DAY_2 = market.TRADING_DAYS[22]
SELECT_DAY_3 = market.TRADING_DAYS[44]
# L2's feature value is missing on SELECT_DAY_3, so its next selection defers here.
SELECT_DAY_4 = market.TRADING_DAYS[45]

# (listing_id, signal_date, action, score, rank) — only target CHANGES are events.
EXPECTED_SIGNALS: tuple[tuple[uuid.UUID, date, str, float | None, int | None], ...] = (
    (LISTING_1, SELECT_DAY_1, "ENTRY", 3.0, 1),
    (LISTING_2, SELECT_DAY_1, "ENTRY", 2.5, 2),
    (LISTING_2, SELECT_DAY_3, "EXIT", None, None),
    (LISTING_2, SELECT_DAY_4, "ENTRY", 2.5, 2),
)

# Every decision day publishes a snapshot. L1 is selected on all 61 days; L2 on
# all but the day its feature is missing, so 2 * days - 1 rows in total.
DECISION_DAY_COUNT = len(market.TRADING_DAYS)
EXPECTED_SELECTION_ROW_COUNT = 2 * DECISION_DAY_COUNT - 1

# Feature rows the reader must find: every bar day for all three listings, minus
# L2 on the third selection day (its value is deliberately absent).
FEATURE_ROW_COUNT = 3 * len(market.BAR_DAYS) - 1
MARKET_ROW_COUNT = 3 * len(market.BAR_DAYS)


def zscore_for(listing_id: uuid.UUID, day: date) -> float | None:
    """The hand-designed close z-score for one listing on one day."""
    if day == market.NO_BAR_DAY:
        return None  # suspended: no bar, so no published feature either
    if listing_id == LISTING_3:
        return 1.0  # always below the threshold
    if day == SELECT_DAY_2:
        return 2.9  # a tie between L1 and L2, broken by listing_id
    if listing_id == LISTING_2 and day == SELECT_DAY_3:
        return None  # missing on purpose: must not be read as 0.0
    return 3.0 if listing_id == LISTING_1 else 2.5


def install(conn) -> None:
    """Install the test-only consumer contract and deterministic feature rows.

    This table is deliberately only the published read shape consumed by Core's
    FeatureReader. Production schema, migrations and producer ownership remain
    in nooshare-indicators; Core CI must not copy or claim that DDL.
    """
    cur = conn.cursor()
    cur.execute("CREATE SCHEMA IF NOT EXISTS indicators")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS indicators.listing_zscore (
            listing_id UUID NOT NULL,
            trade_date DATE NOT NULL,
            period INTEGER NOT NULL CHECK (period > 0),
            close_zscore NUMERIC,
            volume_zscore NUMERIC,
            PRIMARY KEY (listing_id, trade_date, period)
        )
        """
    )
    for listing_id in LISTINGS:
        cur.execute(
            """
            INSERT INTO market.listing (
                listing_id, exchange_code, symbol_code, asset_class, list_date
            ) VALUES (%s, 'sh', %s, 'stock', %s)
            ON CONFLICT (listing_id) DO NOTHING
            """,
            (listing_id, SYMBOLS[listing_id], market.TRADING_DAYS[0]),
        )

    for listing_id in LISTINGS:
        cur.execute(
            """
            INSERT INTO market.listing_price_limit (
                listing_id, asset_class, effective_from, effective_to, limit_applies, limit_ratio
            ) VALUES (%s, 'stock', %s, NULL, TRUE, '10.0000')
            ON CONFLICT (listing_id, effective_from) DO NOTHING
            """,
            (listing_id, date(2020, 1, 2)),
        )

    for listing_id in LISTINGS:
        for day in market.BAR_DAYS:
            # Flat prices: this fixture tests feature-driven selection, not the
            # SMA rule. Volume varies so the rows are not byte-identical.
            cur.execute(
                """
                INSERT INTO market.daily_bar (
                    listing_id, trade_date, open_price, high_price, low_price,
                    close_price, volume_quantity, turnover_amount, prev_close_price
                ) VALUES (%s, %s, '10', '11', '9', '10', %s, '10000', NULL)
                ON CONFLICT (listing_id, trade_date) DO NOTHING
                """,
                (listing_id, day, 1_000_000),
            )
            cur.execute(
                """
                INSERT INTO market.daily_adjustment_factor (
                    listing_id, trade_date, adjustment_method, adjustment_factor
                ) VALUES (%s, %s, 'HFQ', '2')
                ON CONFLICT (listing_id, trade_date, adjustment_method) DO NOTHING
                """,
                (listing_id, day),
            )
            cur.execute(
                """
                INSERT INTO market.daily_bar_hfq (
                    listing_id, trade_date, adjustment_method, open_price, high_price,
                    low_price, close_price, volume_quantity, turnover_amount
                ) VALUES (%s, %s, 'HFQ', '20', '22', '18', '20', %s, '10000')
                ON CONFLICT (listing_id, trade_date) DO NOTHING
                """,
                (listing_id, day, 1_000_000),
            )

    rows = [
        (listing_id, day, PERIOD, value, None)
        for listing_id in LISTINGS
        for day in market.TRADING_DAYS
        if (value := zscore_for(listing_id, day)) is not None
    ]
    cur.executemany(
        """
        INSERT INTO indicators.listing_zscore (
            listing_id, trade_date, period, close_zscore, volume_zscore
        ) VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (listing_id, trade_date, period) DO NOTHING
        """,
        rows,
    )
    cur.close()
    conn.commit()


__all__ = [
    "COOLDOWN_DAYS",
    "DECISION_DAY_COUNT",
    "ENTRY_THRESHOLD",
    "EXPECTED_SELECTION_ROW_COUNT",
    "EXPECTED_SIGNALS",
    "FEATURE_ROW_COUNT",
    "LISTINGS",
    "LISTING_1",
    "LISTING_2",
    "LISTING_3",
    "MARKET_ROW_COUNT",
    "PERIOD",
    "SELECT_DAY_1",
    "SELECT_DAY_2",
    "SELECT_DAY_3",
    "SELECT_DAY_4",
    "TOP_N",
    "install",
    "zscore_for",
]
