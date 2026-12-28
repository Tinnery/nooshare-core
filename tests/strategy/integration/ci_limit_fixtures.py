"""Deterministic price-limit fixtures for the cross-repo execution-rule chain.

One listing per scenario over four official trading days, with Raw + HFQ bars and
the ``market.listing_price_limit`` PIT rows that the production portfolio path
reads. Every expectation in ``test_limit_rule_chain.py`` is hand-computed from
the band the PIT row implies (``pre_close x ratio``, rounded to 2 decimals), so a
wrong band surfaces as a wrong order state rather than as a plausible fill.

Scenarios (decision on D0 = 2024-01-02, execution on D1 = 2024-01-03):

  A LIMIT_UP    D1 one-price limit-up 11.00 (band 10.00 x 1.10)  -> BUY rejected
  B INTRADAY    D1 opens 10.50, locks at 11.00 intraday         -> BUY fills at open
  C LIMIT_DOWN  D2 one-price limit-down 9.18 (10.20 x 0.90)     -> SELL rejected, retried D3
  D IPO         ChiNext listing, D0..D2 have NO band (applies=false), D1 opens
                13.00 = +30%                                    -> BUY fills (no band to breach)
  E NO_PIT      no covering interval at all                     -> UNKNOWN, refused under strict
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

DAYS = [date(2024, 1, d) for d in (2, 3, 4, 5)]
D0, D1, D2, D3 = DAYS
HFQ = Decimal("2")
PIT_FROM = date(2020, 1, 2)

LIMIT_UP_LISTING = uuid.UUID("22222222-2222-4222-8222-000000000001")
INTRADAY_LISTING = uuid.UUID("22222222-2222-4222-8222-000000000002")
LIMIT_DOWN_LISTING = uuid.UUID("22222222-2222-4222-8222-000000000003")
IPO_LISTING = uuid.UUID("22222222-2222-4222-8222-000000000004")
NO_PIT_LISTING = uuid.UUID("22222222-2222-4222-8222-000000000005")

# listing -> (exchange, symbol_code, list_date)
IDENTITIES = {
    LIMIT_UP_LISTING: ("sh", "600101", D0),
    INTRADAY_LISTING: ("sh", "600102", D0),
    LIMIT_DOWN_LISTING: ("sh", "600103", D0),
    IPO_LISTING: ("sz", "300750", D0),
    NO_PIT_LISTING: ("sh", "600105", D0),
}

FLAT = {D0: (10.00, 10.00, 10.00, 10.00)}


def _tail(o: float, h: float, low: float, c: float) -> dict[date, tuple]:
    return {D1: (o, h, low, c), D2: (11.50, 11.60, 11.40, 11.50), D3: (11.40, 11.50, 11.30, 11.40)}


# Raw OHLC per listing per day.
BARS: dict[uuid.UUID, dict[date, tuple]] = {
    # A: D1 is a one-price board at the limit (10.00 x 1.10 = 11.00).
    LIMIT_UP_LISTING: {**FLAT, **_tail(11.00, 11.00, 11.00, 11.00)},
    # B: D1 opens below the limit and locks later — the open is still buyable.
    INTRADAY_LISTING: {**FLAT, **_tail(10.50, 11.00, 10.45, 11.00)},
    # C: D1 normal, D2 one-price limit-down (10.20 x 0.90 = 9.18), D3 recoverable.
    LIMIT_DOWN_LISTING: {
        D0: (10.00, 10.00, 10.00, 10.00),
        D1: (10.20, 10.30, 10.10, 10.20),
        D2: (9.18, 9.18, 9.18, 9.18),
        D3: (9.30, 9.40, 9.20, 9.30),
    },
    # D: ChiNext new listing; D1 opens +30% inside the no-limit window.
    IPO_LISTING: {
        D0: (10.00, 10.20, 9.90, 10.00),
        D1: (13.00, 13.40, 12.80, 13.00),
        D2: (13.10, 13.20, 12.90, 13.10),
        D3: (13.00, 13.10, 12.80, 13.00),
    },
    # E: no PIT interval anywhere -> the band is UNKNOWN.
    NO_PIT_LISTING: {**FLAT, **_tail(10.20, 10.30, 10.10, 10.20)},
}

# (listing, effective_from, effective_to, limit_applies, limit_ratio percent)
PRICE_LIMITS: tuple[tuple[uuid.UUID, date, date | None, bool, str | None], ...] = (
    (LIMIT_UP_LISTING, PIT_FROM, None, True, "10.0000"),
    (INTRADAY_LISTING, PIT_FROM, None, True, "10.0000"),
    (LIMIT_DOWN_LISTING, PIT_FROM, None, True, "10.0000"),
    # ChiNext: no band for the first five trading days, then 20%.
    (IPO_LISTING, D0, D2, False, None),
    (IPO_LISTING, D3, None, True, "20.0000"),
    # NO_PIT_LISTING deliberately has no rows.
)

# Expected fills: (listing, execution day, shares, price incl. 5bp slippage)
EXPECTED_FILL_B = (INTRADAY_LISTING, D1, 1000, Decimal("10.50525"))
EXPECTED_FILL_D = (IPO_LISTING, D1, 1000, Decimal("13.0065"))
EXPECTED_FILL_F = (NO_PIT_LISTING, D1, 1000, Decimal("10.2051"))


def install(conn) -> None:
    """Insert the listings, calendar, bars and PIT limit rows (idempotent)."""
    cur = conn.cursor()
    cur.executemany(
        "INSERT INTO market.trading_calendar (trade_date, is_trading_day) VALUES (%s, TRUE)"
        " ON CONFLICT (trade_date) DO NOTHING",
        [(day,) for day in DAYS],
    )
    for listing_id, (exchange, symbol, list_date) in IDENTITIES.items():
        cur.execute(
            "INSERT INTO market.listing (listing_id, exchange_code, symbol_code,"
            " asset_class, list_date) VALUES (%s, %s, %s, 'stock', %s)"
            " ON CONFLICT (listing_id) DO NOTHING",
            (listing_id, exchange, symbol, list_date),
        )
        for day, (o, h, low, c) in BARS[listing_id].items():
            cur.execute(
                "INSERT INTO market.daily_bar (listing_id, trade_date, open_price,"
                " high_price, low_price, close_price, volume_quantity, turnover_amount,"
                " prev_close_price) VALUES (%s,%s,%s,%s,%s,%s,%s,'0',NULL)"
                " ON CONFLICT (listing_id, trade_date) DO NOTHING",
                (listing_id, day, str(o), str(h), str(low), str(c), 1_000_000),
            )
            cur.execute(
                "INSERT INTO market.daily_adjustment_factor (listing_id, trade_date,"
                " adjustment_method, adjustment_factor) VALUES (%s,%s,'HFQ',%s)"
                " ON CONFLICT (listing_id, trade_date, adjustment_method) DO NOTHING",
                (listing_id, day, str(HFQ)),
            )
            cur.execute(
                "INSERT INTO market.daily_bar_hfq (listing_id, trade_date, adjustment_method,"
                " open_price, high_price, low_price, close_price, volume_quantity,"
                " turnover_amount) VALUES (%s,%s,'HFQ',%s,%s,%s,%s,%s,'0')"
                " ON CONFLICT (listing_id, trade_date) DO NOTHING",
                (
                    listing_id,
                    day,
                    str(Decimal(str(o)) * HFQ),
                    str(Decimal(str(h)) * HFQ),
                    str(Decimal(str(low)) * HFQ),
                    str(Decimal(str(c)) * HFQ),
                    1_000_000,
                ),
            )
    for listing_id, eff_from, eff_to, applies, ratio in PRICE_LIMITS:
        cur.execute(
            "INSERT INTO market.listing_price_limit (listing_id, asset_class,"
            " effective_from, effective_to, limit_applies, limit_ratio)"
            " VALUES (%s, 'stock', %s, %s, %s, %s)"
            " ON CONFLICT (listing_id, effective_from) DO NOTHING",
            (listing_id, eff_from, eff_to, applies, ratio),
        )
    cur.close()
    conn.commit()


__all__ = [
    "BARS",
    "D0",
    "D1",
    "D2",
    "D3",
    "DAYS",
    "EXPECTED_FILL_B",
    "EXPECTED_FILL_D",
    "EXPECTED_FILL_F",
    "IDENTITIES",
    "INTRADAY_LISTING",
    "IPO_LISTING",
    "LIMIT_DOWN_LISTING",
    "LIMIT_UP_LISTING",
    "NO_PIT_LISTING",
    "PRICE_LIMITS",
    "install",
]
