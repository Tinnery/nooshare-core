"""ST risk-warning periods for listings (2026-12-04 ruling B).

A real market fact, NOT a state machine: ST status cannot be derived from
the flat listing columns, and the upstream has 1,312 real ST periods across
996 codes. It is kept as an explicit validity interval (NOT change-point):
effective_from is the first ST day, effective_to the LAST ST day inclusive,
NULL meaning still in force. The next interval's from minus one day is the
derivation rule; a DB trigger rejects overlapping intervals.

Value domain — evidence-bound. Upstream st_status_pit has 1,312 rows and
ALL st_type = 'ST' (single value); ju.st_period carries no status code at
all. Therefore the only code with evidence is 'ST', enforced by CHECK.
PR #38 proposed NORMAL/ST/*ST, but *ST has no upstream field and NORMAL is
absence of a row, so neither is fabricated here.

Deleted vs PR #38:
  reason          zero upstream source
  is_current      upstream truth is end_date; is_current mislabels 800 rows
  refreshed_at    write time, excluded by ruling
  change-point    cannot express "ST ended on date D"; explicit interval can

Boundary convention (proven on all 1,312 pairs): ju.st_period.end_date is
INCLUSIVE; base st_status_pit.effective_to = end_date + 1 (exclusive).
This table uses the inclusive convention, matching listing_name_history.
"""

import uuid
from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKeyConstraint, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base

ST_CODE = "ST"


class ListingRiskStatus(Base):
    """One ST-warning interval per listing. NORMAL is the absence of any
    covering row; the gap between two intervals is a normal (non-ST) period.

    Stock scope is DB-enforced (review P1-4): the composite FK
    (listing_id, asset_class) -> listing(listing_id, asset_class) plus the
    CHECK-locked asset_class column make it impossible to attach an ST
    interval to a non-stock listing. The constant column is the FK itself,
    not a decorative constant (precedent: risk_status_code = 'ST').
    """

    __tablename__ = "listing_risk_status"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="risk_interval_sane",
        ),
        CheckConstraint(
            "risk_status_code = 'ST'",
            name="risk_status_code_evidence_bound",
        ),
        CheckConstraint("asset_class = 'stock'", name="asset_class_stock_scope"),
        ForeignKeyConstraint(
            ["listing_id", "asset_class"],
            [
                f"{MARKET_SCHEMA}.listing.listing_id",
                f"{MARKET_SCHEMA}.listing.asset_class",
            ],
            name="fk_listing_risk_status_listing_scope",
        ),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Market-valid ST warning intervals; effective_to is last valid "
                "day (inclusive), NULL = still in force. NORMAL = no covering row. "
                "Stock scope enforced via composite FK on (listing_id, asset_class). "
                "No reason/write-time/state column. No backfill here."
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
    risk_status_code: Mapped[str] = mapped_column(Text, nullable=False)
