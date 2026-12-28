"""Current HFQ adjustment factor per (listing, trade_date, adjustment_method).

One row per listing per trade date per adjustment method. The natural key IS
the primary key — there is no factor set, no surrogate id, no run id, no
version chain.

Ruling (design TD §13.1, 2026-12-04) — the Factor Set model is withdrawn:

  before   adjustment_factor_set(factor_set_id, name, method, base_date)
           daily_adjustment_factor(factor_set_id, listing_id, trade_date)
  after    daily_adjustment_factor(listing_id, trade_date, adjustment_method)

* A factor set was a product-version label. Under the current-state model a
  natural key has exactly one accepted value, so a second set of the same
  method has nothing to hold. base's two production sets
  (hfq_v1_from_hfq_daily, hfq_v2_raw_gbbq) are both HFQ and differ only by
  algorithm — a VCS concern, not a row concern.
* ``adjustment_method`` stays in the key as the contract label consumers
  filter on (``WHERE adjustment_method = 'HFQ'``). The value domain is
  evidence-bound to HFQ only:
      HFQ  cumulative multiplier anchored at 1.0 on the listing's first bar,
           P_hfq(d) = P_raw(d) * adjustment_factor(d). Not derivable.
      QFQ  QFQ(d) == HFQ(d) / HFQ(latest trade date of the listing). Purely
           derivable from HFQ rows, therefore NOT stored — derive it at read
           time. Storing it would also mean rewriting a listing's whole QFQ
           history on every new ex-dividend event.
  A second method is admitted only when a non-derivable one exists; that is a
  forward migration widening the CHECK, not a new table.

Anchor contract (table level, not a column): factor == 1.0 on the listing's
first bar; multiply raw price by the factor to get HFQ.

There are deliberately NO state, version, lineage or write-time columns here.
A bad factor must fail the insert, not be recorded with a status.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Numeric, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base

# factor precision proposal; confirm against real Tong/Uni samples before
# any cutover of accepted history (24,12 — a ratio needs more headroom than a price)
FACTOR = Numeric(24, 12)

HFQ = "HFQ"

# Evidence-bound value domain. QFQ is deliberately absent: it is derivable.
ADJUSTMENT_METHODS = (HFQ,)

# Rendered value list for the CHECK. (A one-element tuple's repr is `('HFQ',)`,
# which is not valid SQL — the list is joined explicitly.)
_METHOD_LIST_SQL = ", ".join(repr(m) for m in ADJUSTMENT_METHODS)


class DailyAdjustmentFactor(Base):
    """Current adjustment factor for one listing on one trade date.

    P_adjusted(d) = P_raw(d) * adjustment_factor(d)

    natural key = (listing_id, trade_date, adjustment_method). It joins to
    daily_bar on (listing_id, trade_date) — no surrogate id lines the two up.
    """

    __tablename__ = "daily_adjustment_factor"
    __table_args__ = (
        CheckConstraint(
            f"adjustment_method IN ({_METHOD_LIST_SQL})", name="adjustment_method_domain"
        ),
        CheckConstraint("adjustment_factor > 0", name="factor_positive"),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Current adjustment factor; natural key (listing_id, trade_date, "
                "adjustment_method). Only HFQ is stored (anchored at 1.0 on the "
                "listing's first bar; multiply raw price). QFQ is derived at read "
                "time as HFQ(d)/HFQ(latest) and is not stored. No factor set, no "
                "version, no write-time."
            ),
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{MARKET_SCHEMA}.listing.listing_id"),
        primary_key=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    adjustment_method: Mapped[str] = mapped_column(Text, primary_key=True)
    adjustment_factor: Mapped[Decimal] = mapped_column(FACTOR, nullable=False)
