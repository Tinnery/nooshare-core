"""Per-listing price-limit intervals, including "no price limit" (design TD §13.1).

NOT a venue-level rule matrix (exchange x asset_class x segment x risk x
time). The upstream has already resolved that matrix down to per-stock
results, and the matrix form carries an unresolvable ambiguity ('ALL'
wildcard rows with no priority column). The per-listing interval form matches
how the data is actually consumed: "what is this stock's price limit on this
date".

Evidence (measured 2026-12-04, nooshare_dev):

  ju.limit_ratio      8,362 rows / 5,505 codes / 2008-02-28..today,
                      interval (stock_code, start_date, end_date),
                      same 5,505-code universe as ju.valuation
  values              three levels only: 5.0 (ST) / 10.0 (main board) /
                      20.0 (ChiNext + STAR), all non-null, none <= 0,
                      unit is PERCENT kept verbatim (5.0 means 5%)
  overlap             0 overlapping pairs across all 8,362 rows
  bad ranges          0 (no end_date < start_date)
  ST linkage          already baked in upstream: 000004 flips 5.0 <-> 10.0
                      five times across ST enter/leave periods, so no
                      join with listing_risk_status is needed and no
                      risk_status_code dimension is stored
  is_current          mislabels rows (5,217 marked vs 5,505 open-ended);
                      ignored — end_date is the only truth, same rule as
                      listing_risk_status backfill

Why limit_applies exists (ruling 2026-12-04, design TD §13.1):

  The upstream encodes "no price limit" as the ABSENCE of a covering row.
  Of 123 IPOs listed 2024-01..2025-06, 122 have a first limit_ratio interval
  that starts 7 calendar days (5 trading days) AFTER list_date — the exchange
  rule "no price limit for the first 5 trading days". The one exception
  (302132) has its interval start on list_date and needs no synthesis.

  A covering row therefore states one of two facts, and the row must say
  which:

    limit_applies = TRUE   limit_ratio > 0   the daily band applies at ratio
    limit_applies = FALSE  limit_ratio NULL  the exchange applied NO limit

  Absence of a row keeps its standing meaning everywhere in this schema:
  UNKNOWN / NOT COVERED — never "no limit". Without limit_applies, loading
  ju.limit_ratio verbatim would make a new listing's first five days
  indistinguishable from a coverage gap, and a limit-up screener or a
  backtest price clamp would silently treat a known market fact as missing.

  Only one synthesis rule is admitted for limit_applies = FALSE rows:
  [list_date, first_limit_start - 1] when first_limit_start > list_date.
  Other no-limit cases (resumption after restructuring, etc.) stay an open
  gap until an explicit source exists (design TD §13.3).

Coverage: ju.limit_ratio holds only SH/SZ A-share codes (prefixes
00/30/60/68). ETF, BSE and bond limits have no source.

Derivability: NOT derivable from bars (limit-up days are noisy proxies)
and NOT derivable from schema columns (board segment is not stored;
the 10% vs 20% split needs board knowledge). Consumers exist:
research.market_limit_up_observation and iwen.limit_up.

Deleted vs PR #38 (and why):
  exchange_code / asset_class   absorbed by listing_id (flat listing)
  market_segment                upstream encodes board into the ratio
                                itself; board is derivable from the code
                                prefix (official exchange numbering)
  risk_status_code              ST linkage already baked into the ratios
  price_limit_reference         no source; fixed exchange convention
  price_tick_size               no source; a market-wide constant
                                (0.01 CNY for stocks for 15+ years) —
                                code-level knowledge, not stored data
  buy_lot_size / sell_lot_size  no source; 100-share lots are a constant,
                                and A-share sells have no lot granularity
                                at all (sell_lot_size is not even a valid
                                concept here)
  sellable_after_trading_days   no source; T+1 (stocks) / T+0 (convertible
                                bonds) is an asset-class constant with
                                zero changes since 2008 — code-level rule

Interval semantics identical to listing_name_history / listing_risk_status
/ listing_trading_status / listing_share_capital: effective_from is the
first day the limit holds, effective_to the LAST day inclusive, NULL =
still in force. Calendar-day gaps between consecutive intervals are
weekends/holidays (measured: the two most common gaps are 2 and 1 days); a
TRADING day inside a gap has no covering row and is UNKNOWN. A DB trigger
rejects overlapping intervals (btree_gist unavailable on this PG 18.1
install). No backfill in this change; the table fixes the contract.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKeyConstraint, Numeric, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base


class ListingPriceLimit(Base):
    """One price-limit interval per listing.

    natural key = (listing_id, effective_from). effective_to inclusive,
    NULL = still in force; a trigger rejects overlap. The ratio is the
    upstream percent value verbatim (5.0 / 10.0 / 20.0); no decimal
    fraction conversion.

    A covering row is an explicit fact:
      limit_applies = TRUE  -> limit_ratio > 0 (band applies)
      limit_applies = FALSE -> limit_ratio IS NULL (exchange applied no limit)
    No covering row = UNKNOWN / not covered (never "no limit").

    Stock scope is DB-enforced (review P1-4): composite FK
    (listing_id, asset_class) with CHECK-locked asset_class.
    """

    __tablename__ = "listing_price_limit"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="price_limit_interval_sane",
        ),
        CheckConstraint(
            "limit_applies = (limit_ratio IS NOT NULL)",
            name="limit_applies_matches_ratio",
        ),
        CheckConstraint(
            "limit_ratio IS NULL OR limit_ratio > 0",
            name="limit_ratio_positive",
        ),
        CheckConstraint("asset_class = 'stock'", name="asset_class_stock_scope"),
        ForeignKeyConstraint(
            ["listing_id", "asset_class"],
            [
                f"{MARKET_SCHEMA}.listing.listing_id",
                f"{MARKET_SCHEMA}.listing.asset_class",
            ],
            name="fk_listing_price_limit_listing_scope",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Per-listing daily price-limit intervals (ju.limit_ratio, "
                "unit percent kept verbatim: 5.0 ST / 10.0 main board / "
                "20.0 ChiNext+STAR); effective_to is last valid day "
                "(inclusive), NULL = still in force. A covering row is an "
                "explicit fact: limit_applies=TRUE means the band applies at "
                "limit_ratio; limit_applies=FALSE (limit_ratio NULL) means the "
                "exchange applied NO price limit (e.g. a new listing's first "
                "five trading days, which upstream encodes as an absent row). "
                "No covering row = UNKNOWN. Stock scope enforced via composite "
                "FK on (listing_id, asset_class). ST linkage is already baked "
                "into upstream ratios, so no risk-status dimension. Not a "
                "venue-level rule matrix: no wildcard segments, no tick/lot/T+1 "
                "constants. No backfill here."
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
    limit_applies: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        comment="TRUE: the daily price band applies (limit_ratio > 0). "
        "FALSE: the exchange applied no price limit on these dates "
        "(limit_ratio NULL).",
    )
    limit_ratio: Mapped[Decimal | None] = mapped_column(
        Numeric(9, 4), comment="Daily limit in PERCENT, verbatim (5.0 = 5%)."
    )
