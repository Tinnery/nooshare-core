"""strategy_lab.universe_membership — one listing's membership interval in a dataset.

Logical owner: nooshare-strategy. Physical DDL authority: nooshare-warehouse.

Intervals are HALF-OPEN: ``valid_from`` is inclusive, ``valid_to_exclusive`` is
exclusive, and NULL means "no known end within this dataset's range". The dataset
header's own range is inclusive on both ends, so a still-listed security is stored
with ``valid_to_exclusive = header.end_date + 1 day``. Keeping the stored form
half-open removes every boundary ambiguity from membership queries.

Delisting boundary (user ruling 2026-12-13, evidence in the Strategy task book):
``market.listing.delist_date`` is the removal/effective date, NOT the last trading
day — of 317 delisted stocks, 95 still traded on that date, 188 stopped earlier
and none later, with gaps up to 406 days. So the delist day itself IS a member day
(``valid_to_exclusive = delist_date + 1``): excluding it would drop real tradable
sample days, while including the inert tail costs nothing because a day without a
bar is not tradable — that is Backtest's decision, not the universe's.

No foreign key to ``market.listing``: this follows ``strategy_lab.signal_dataset``
and keeps an immutable research record independent of later changes to the
identity table. ``listing_id`` still carries the Marketdata Listing UUID, never a
bare stock code.

Overlap between intervals of the same listing is NOT DB-enforced: this PostgreSQL
install ships no extensions (``btree_gist`` unavailable, the same limitation
documented on ``market.listing_name_history``), so an EXCLUDE constraint is not
available. Overlap is rejected twice in the producer instead — by the Strategy
writer and by the UniverseDataset validator — and both paths have tests.
"""

import uuid
from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base


class UniverseMembershipRow(Base):
    __tablename__ = "universe_membership"
    __table_args__ = (
        CheckConstraint(
            "valid_to_exclusive IS NULL OR valid_from < valid_to_exclusive",
            name="universe_membership_interval_nonempty",
        ),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": (
                "Membership intervals of one UniverseDataset, half-open "
                "[valid_from, valid_to_exclusive). PK (dataset, listing, "
                "valid_from) also serves the only production read pattern — load "
                "every interval of a dataset once and cache it — so no extra "
                "date index is created. Immutable with the header; a trigger "
                "rejects UPDATE."
            ),
        },
    )

    universe_dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{STRATEGY_LAB_SCHEMA}.universe_dataset.universe_dataset_id"),
        primary_key=True,
    )
    listing_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    valid_from: Mapped[date] = mapped_column(Date, primary_key=True)
    valid_to_exclusive: Mapped[date | None] = mapped_column(Date)
