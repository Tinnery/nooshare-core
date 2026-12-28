"""Share-capital intervals per listing (2026-12-04 ruling, user-confirmed).

The only independent market fact in PR #38's daily_market_stat that has an
upstream source: share counts. Measured 2026-12-04 (nooshare_dev):

  ju.valuation        125,525 rows / 5,505 codes (94% of 5,852 live stocks)
                      2008-02-28..today, interval (start_date, end_date),
                      refreshed daily (latest 2026-12-03)
  overlap             0 overlapping pairs across all 125,525 rows
  values              capitalization / circulating_cap non-null and
                      non-negative everywhere; circulating_cap <=
                      capitalization holds in ALL rows; 0 zero rows

Unit: JQData reports share counts in 万股 (10k shares). Kept verbatim, no
per-share normalization — same ruling as corporate_action's per-10 values.

Derived columns refused (proven derivable, 8/8 exact match):
  market_cap            = capitalization x close / 10,000
  circulating_market_cap = circulating_cap x close / 10,000
  turnover_ratio        = volume x 100 / (circulating_cap x 10,000)
A daily snapshot row (PR #38 form: listing x trade_date, 7 nullable value
columns, 6 nested checks all trivially true on NULL) is an expansion of
this interval table and is NOT stored.

No-source column refused: free_float_share_count — JQData carries only
"circulating" (流通), never "free float"; nothing upstream to fill it.

Interval semantics match listing_name_history / listing_risk_status /
listing_trading_status: effective_from is the first day the share counts
hold, effective_to the LAST day inclusive, NULL = still in force. A DB
trigger rejects overlapping intervals (btree_gist unavailable on this
PG 18.1 install). No backfill in this change; the table fixes the contract.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKeyConstraint, Numeric, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base


class ListingShareCapital(Base):
    """One share-capital interval per listing.

    natural key = (listing_id, effective_from). effective_to inclusive,
    NULL = still in force; the gap between intervals is the derivation
    rule, a trigger rejects overlap. Both counts are JQData 万股 verbatim.

    Column names carry the unit (review P1-5): total_shares_10k /
    float_shares_10k — the values are 10k-share counts, so 100,000 means
    one billion shares. Stock scope is DB-enforced via the composite FK
    (listing_id, asset_class) with CHECK-locked asset_class (review P1-4).
    """

    __tablename__ = "listing_share_capital"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="share_capital_interval_sane",
        ),
        CheckConstraint(
            "total_shares_10k >= 0 AND float_shares_10k >= 0",
            name="share_counts_10k_nonnegative",
        ),
        CheckConstraint(
            "float_shares_10k <= total_shares_10k",
            name="float_shares_10k_within_total",
        ),
        CheckConstraint("asset_class = 'stock'", name="asset_class_stock_scope"),
        ForeignKeyConstraint(
            ["listing_id", "asset_class"],
            [
                f"{MARKET_SCHEMA}.listing.listing_id",
                f"{MARKET_SCHEMA}.listing.asset_class",
            ],
            name="fk_listing_share_capital_listing_scope",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Share-capital validity intervals (ju.valuation capitalization/"
                "circulating_cap, unit 10k shares kept verbatim and explicit "
                "in the _10k column names); effective_to is last valid day "
                "(inclusive), NULL = still in force. Stock scope enforced via "
                "composite FK on (listing_id, asset_class). Market cap and "
                "turnover are derivable (capitalization x close; volume / "
                "float) and are NOT stored. Free-float has no upstream source "
                "and no column. No backfill here."
            ),
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    asset_class: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="stock",
        server_default="stock",
        comment="Scope pin: stock-only facts. CHECK-locked to 'stock'; "
        "composite FK target listing(listing_id, asset_class).",
    )
    effective_from: Mapped[date] = mapped_column(Date, primary_key=True)
    effective_to: Mapped[date | None] = mapped_column(Date)
    total_shares_10k: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    float_shares_10k: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
