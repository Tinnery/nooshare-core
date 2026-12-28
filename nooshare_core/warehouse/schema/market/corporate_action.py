"""Corporate actions: typed events with their terms in one table (design TD §13.1).

A corporate action is an independent market fact: it cannot be derived from
bars, it has its own grain (a listing, an event type, an effective date), and
the adjustment factor is computed from it.

Ruling (2026-12-04, design TD §13.1) — two structural changes vs the previous
"category=1 parameters" table:

1. action_type_code joins the natural key.
   Evidence (tong.gbbq, measured 2026-12-04): 10,369 (stock_code, date) pairs
   carry more than one event category, while (stock_code, date, category) has
   zero duplicates. A key of (listing_id, effective_date) could therefore hold
   only one event class for ever — it compressed the domain by construction.
   The key is now (listing_id, action_type_code, effective_date).

2. Event and Terms are ONE table.
   The PR #30 draft split corporate_action_event / corporate_action_terms 1:1.
   Terms have no independent grain — a terms row without its event is
   meaningless — so the split adds a join and nothing else. Each action type
   binds its own terms columns with a CHECK, so the two can never disagree.

Admitted action types (evidence-bound, like every other value domain here):

  ex_dividend_rights   tong.gbbq category = 1 — 除权除息: 69,398 rows /
                       6,779 symbols, every value non-null and non-negative.
                       Terms (original per-10-share units, no silent division):
                         cash_dividend_per_10              c1 / 10  现金
                         rights_price                      c2       配股价
                         bonus_and_capitalization_per_10   c3 / 10  送股+转增
                         rights_shares_per_10              c4 / 10  配股
                       c3 is bonus shares PLUS capitalization-from-reserve
                       COMBINED (source limitation, review P1-6).

Other gbbq categories are real market facts but their semantics are not yet
reconciled against a second source (design TD §13.3), so they are NOT admitted:
category 11 share split/consolidation (1,806 rows, ETF-dominated), category 5
share-capital change (feeds listing_share_capital, not an event here),
2/3/8/9/10 share listings, 6 placement, 7 buyback, 13/14 warrants. Admitting
one is a forward migration: widen the CHECK value domain and add its terms
CHECK. The key already supports several events on one day.

Not stored, and why:
  event_status          a state machine column — an invalid event fails the
                        insert instead of being recorded with a status
  announcement / record / payment dates
                        gbbq.pub_date equals the ex-date in 100% of rows;
                        ju.dividend is cash totals per report period (a
                        different grain). No reliable source yet.
  uuid surrogate        the natural key is the identity

Stock scope is DB-enforced (review P1-4): composite FK (listing_id,
asset_class) with a CHECK-locked asset_class.
"""

from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKeyConstraint, Numeric, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base

EX_DIVIDEND_RIGHTS = "ex_dividend_rights"

# Evidence-bound value domain. Widen by forward migration when another action
# type's semantics are reconciled (design TD §13.3).
ACTION_TYPE_CODES = (EX_DIVIDEND_RIGHTS,)

# Rendered value list for the CHECK (a one-element tuple's repr is not SQL).
_TYPE_LIST_SQL = ", ".join(repr(t) for t in ACTION_TYPE_CODES)

# Terms columns that ex_dividend_rights must fill. A NULL there means the
# source did not provide a value, which no category-1 row has ever done.
_EX_DIVIDEND_TERMS = (
    "cash_dividend_per_10",
    "rights_price",
    "bonus_and_capitalization_per_10",
    "rights_shares_per_10",
)

# The four columns are nullable at the column level so a future action type
# with different terms can use the same table. This CHECK restores NOT NULL
# exactly where the type requires it, in implication form so that a later
# action type is added by OR-ing its own branch, not by rewriting this one.
_TYPE_TERMS_BINDING = (
    f"action_type_code <> '{EX_DIVIDEND_RIGHTS}' OR ("
    + " AND ".join(f"{c} IS NOT NULL" for c in _EX_DIVIDEND_TERMS)
    + ")"
)


class CorporateAction(Base):
    """One corporate-action event of one type per listing per effective date.

    natural key = (listing_id, action_type_code, effective_date).

    Admitted today: ex_dividend_rights only (tong.gbbq category=1), whose
    four NUMERIC terms map 1:1 to c1..c4 in their ORIGINAL per-10-share unit.
    bonus_and_capitalization_per_10 is bonus shares PLUS
    capitalization-from-reserve COMBINED — the old name stock_dividend_per_10
    suggested bonus-only and would corrupt adjustment-factor math on read.

    Stock scope is DB-enforced (review P1-4): composite FK
    (listing_id, asset_class) with CHECK-locked asset_class.
    """

    __tablename__ = "corporate_action"
    __table_args__ = (
        CheckConstraint(
            f"action_type_code IN ({_TYPE_LIST_SQL})", name="action_type_domain"
        ),
        # If the type is ex_dividend_rights then all four terms are required
        # (the only admitted type today, so every row carries all four values).
        # Other types will add their own branch.
        CheckConstraint(_TYPE_TERMS_BINDING, name="ex_dividend_terms_required"),
        CheckConstraint("cash_dividend_per_10 >= 0", name="cash_dividend_nonnegative"),
        CheckConstraint("rights_price >= 0", name="rights_price_nonnegative"),
        CheckConstraint(
            "bonus_and_capitalization_per_10 >= 0",
            name="bonus_capitalization_nonnegative",
        ),
        CheckConstraint(
            "rights_shares_per_10 >= 0", name="rights_shares_nonnegative"
        ),
        CheckConstraint("asset_class = 'stock'", name="asset_class_stock_scope"),
        ForeignKeyConstraint(
            ["listing_id", "asset_class"],
            [
                f"{MARKET_SCHEMA}.listing.listing_id",
                f"{MARKET_SCHEMA}.listing.asset_class",
            ],
            name="fk_corporate_action_listing_scope",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Corporate actions: one event type per listing per effective "
                "date. Natural key (listing_id, action_type_code, "
                "effective_date) — several action types may share a date. "
                "Admitted type: ex_dividend_rights (tong.gbbq category=1), "
                "four non-null non-negative values in original per-10-share "
                "units; c3 is bonus+capitalization combined "
                "(bonus_and_capitalization_per_10). Each type binds its own "
                "terms columns with a CHECK. Stock scope enforced via composite "
                "FK on (listing_id, asset_class). No status, no announcement/"
                "record/payment dates, no version/lineage/write-time. "
                "No backfill here."
            ),
        },
    )

    listing_id: Mapped[UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    action_type_code: Mapped[str] = mapped_column(
        Text,
        primary_key=True,
        comment="Action type; value domain CHECK-bound (today: ex_dividend_rights).",
    )
    effective_date: Mapped[date] = mapped_column(Date, primary_key=True)
    asset_class: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="stock",
        server_default="stock",
        comment="Scope pin: stock-only facts. CHECK-locked to 'stock'; "
        "composite FK target listing(listing_id, asset_class).",
    )
    cash_dividend_per_10: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    rights_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    bonus_and_capitalization_per_10: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 4)
    )
    rights_shares_per_10: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
