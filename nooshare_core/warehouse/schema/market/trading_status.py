"""Trading-suspension intervals for listings (2026-12-04 ruling B).

A real market fact, NOT a state machine: a missing bar cannot distinguish
suspension from delisting, an unlisted symbol or a source gap (in 2024,
171 of 2,289 sh6 tickers had fewer than 242 daily bars, minimum 6; across
15.6M tong daily rows only ONE has volume=0). So suspension is kept as an
explicit validity interval, NOT a change-point and NOT a derived bar fact.

effective_from is the first suspended day, effective_to the LAST suspended
day inclusive, NULL meaning still suspended. The next interval's from minus
one day is the derivation rule; a DB trigger rejects overlapping intervals.

Value domain — no code column. The only identified upstream signal is
JQData's `paused` boolean flag (uni/docs/jqdata-recommendation.md:52), which
is NOT collected in any current table; no string status code has evidence.
A constant code would be a derivable column and is therefore omitted:
normal trading is the absence of a covering row, as with listing_risk_status.

Deleted vs PR #38:
  status_code     free TEXT, no value domain evidence, constant if admitted
  reason          zero upstream source
  change-point    cannot express "suspension ended on date D"; interval can

No backfill here: the upstream paused flag has not been ingested.
"""

import uuid
from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base


class ListingTradingStatus(Base):
    """One suspension interval per listing. Normal trading is the absence of
    any covering row; the gap between two intervals is a trading period.
    """

    __tablename__ = "listing_trading_status"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="trading_interval_sane",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Market-valid trading suspension intervals; effective_to is "
                "last suspended day (inclusive), NULL = still suspended. "
                "Normal trading = no covering row. Only the suspension event "
                "is modelled: no status code (upstream paused is boolean and "
                "uncollected), no reason/write-time/state column. No backfill."
            ),
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{MARKET_SCHEMA}.listing.listing_id"),
        primary_key=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, primary_key=True)
    effective_to: Mapped[date | None] = mapped_column(Date)
