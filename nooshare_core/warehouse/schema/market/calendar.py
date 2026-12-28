"""Minimal market trading calendar (2026-12-04 ruling).

One explicit open/closed fact per calendar date. Closed dates are stored so
that "no bar" can be distinguished from "market was closed" (design v1 §10.10
Removal Test / D3-10 MARKET_CLOSED).

Scope decisions — four candidate designs were read, none copied wholesale.
Upstream ju.trading_day and public.trading_calendar hold ONLY a combined CN
calendar (4,550 rows, no false rows, market constant 'CN'). Design v1 D5-3
forbids inventing three exchange calendars without evidence (U-19/U-20).

Kept:
  trade_date     natural key; one row per date, open or closed
  is_trading_day real market fact; false rows must be genuinely loaded later

Deleted (each was a candidate field from one of the four designs):
  exchange_code  upstream cannot supply per-exchange evidence; a constant
                 would be a dead column, three invented values a fabrication
  holiday_name   zero consumers; 'closed' fact already carried by the bool
  session*       no source, no consumer (C-22/U-20); separate domain
  effective_* / known_* / recorded_at / available_at
                 version / write-time — excluded by user ruling
  calendar_id / calendar_day_id / venue_id / year
                 surrogate keys + venue + year partition (design v2) conflict
                 with the flat natural-key model and have no source

No backfill in this change: the source has no false rows, so loading it would
fabricate completeness. The weekend CHECK enforces the only derivable rule:
a weekend can never be an open day. Legal-holiday weekdays remain an open
data gap until an official closed-day source exists.
"""

from datetime import date

from sqlalchemy import Boolean, CheckConstraint, Date
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base


class TradingCalendar(Base):
    """One open/closed market fact per date; closed dates stored explicitly.

    No venue, no session, no version, no write-time, no backfill (yet).
    """

    __tablename__ = "trading_calendar"
    __table_args__ = (
        CheckConstraint(
            "NOT is_trading_day OR EXTRACT(ISODOW FROM trade_date) <= 5",
            name="weekend_closed",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "One open/closed market fact per calendar date; closed dates are "
                "stored. No venue/session/version/write-time. No backfill: upstream "
                "has no closed-day rows."
            ),
        },
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    is_trading_day: Mapped[bool] = mapped_column(Boolean, nullable=False)
