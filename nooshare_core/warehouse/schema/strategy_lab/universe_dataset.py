"""strategy_lab.universe_dataset — immutable historical universe header.

Logical owner: nooshare-strategy. Physical DDL authority: nooshare-warehouse.

One row per published UniverseDataset: the definition identity that produced it,
the requested date range (both ends inclusive), the membership content hash, the
source fingerprints actually read, the builder semantics version, and the audit
trail of what was EXCLUDED and why.

Why this is a separate artifact from ``strategy_run.universe``: a static universe
JSON says "these listings, for the whole run", while a UniverseDataset says "this
listing was in scope from X to Y", so membership can be checked per signal date.
The two are not interchangeable, and a static list must never be relabelled as a
dataset.

Identity vs content: ``universe_dataset_id`` is identity, ``membership_content_hash``
is content integrity. Two builds over different source snapshots may share a hash
(identical membership) and still get distinct ids; a StrategyRun references the id
and records the hash. The hash covers only (listing_id, valid_from,
valid_to_exclusive) triples — never ``created_at`` — so independent builds of the
same membership agree.

``temporal_semantics`` is ``valid_time`` and nothing else: ``market.listing``
carries no known_at / revision columns (its ORM states "NO write-time columns"),
so membership is reconstructed from validity dates, not from what was knowable at
the time. A bitemporal label here would be a capability claim the data cannot
support.
"""

from datetime import date, datetime

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base

_HEX64 = r"^[0-9a-f]{64}$"
_COMMIT = r"^[0-9a-f]{7,40}$"


class UniverseDatasetHeader(Base):
    __tablename__ = "universe_dataset"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="universe_dataset_range_sane"),
        CheckConstraint(
            "definition_sha256 ~ '" + _HEX64 + "'",
            name="universe_dataset_definition_sha256_is_hex64",
        ),
        CheckConstraint(
            "membership_content_hash ~ '" + _HEX64 + "'",
            name="universe_dataset_content_hash_is_hex64",
        ),
        CheckConstraint(
            "strategy_repo_commit_hash ~ '" + _COMMIT + "'",
            name="universe_dataset_commit_is_real",
        ),
        # A published dataset is never empty: "no listing matched" is a build
        # failure to report, not a dataset to store.
        CheckConstraint("member_interval_count >= 1", name="universe_dataset_not_empty"),
        CheckConstraint(
            "distinct_listing_count >= 1", name="universe_dataset_has_listings"
        ),
        # Only implemented semantics may be claimed. Adding a value here requires
        # the producer to actually support it.
        CheckConstraint(
            "temporal_semantics = 'valid_time'",
            name="universe_dataset_temporal_semantics_domain",
        ),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": (
                "Immutable UniverseDataset header: definition identity, inclusive "
                "date range, membership content hash, source fingerprints and the "
                "exclusion audit trail. Valid-time only (no known-time column "
                "exists upstream). Published rows are never updated; a trigger "
                "rejects UPDATE. Corrections publish a new dataset_id."
            ),
        },
    )

    universe_dataset_id: Mapped[object] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )

    # Definition identity (the definition itself lives in code, versioned by Git)
    definition_id: Mapped[str] = mapped_column(Text, nullable=False)
    definition_version: Mapped[str] = mapped_column(Text, nullable=False)
    definition_sha256: Mapped[str] = mapped_column(Text, nullable=False)

    # Requested generation range, both ends inclusive
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)

    temporal_semantics: Mapped[str] = mapped_column(
        Text, nullable=False, default="valid_time", server_default="valid_time"
    )

    # Membership content identity (excludes created_at and the dataset id)
    membership_content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    member_interval_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    distinct_listing_count: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # How the membership was computed, and what was left out
    builder_semantics_version: Mapped[str] = mapped_column(Text, nullable=False)
    exclusion_summary: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    # Input evidence: the source products actually read (product, fields, range,
    # row count, content hash). Not the same thing as the membership hash: the
    # same membership can come from different snapshots.
    source_fingerprints: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    strategy_repo_commit_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
