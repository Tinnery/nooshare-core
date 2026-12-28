"""strategy_lab.strategy_run — StrategyRun identity (logical owner: nooshare-strategy).

Physical DDL authority: nooshare-warehouse (design matrix.md §4; user ruling
2026-12-10 centralizing ORM/DDL/Alembic). One row per immutable strategy run.
A StrategyRun binds the plugin source identity, parameters, input fingerprints,
and the published Signal Dataset's schema version + content hash + row count.

Per the construction task book, a published StrategyRun's Signal Dataset is
immutable: corrections create a NEW StrategyRun, never an UPDATE of this row's
dataset identity fields.

Identity honesty: revision 0007 made the three source-identity columns NOT NULL
and backfilled missing values with the literal 'unknown'. NOT NULL alone does
not make an identity *verified*, so ``identity_verification`` records whether the
run's provenance was actually established, and the DB rejects VERIFIED for rows
whose commit hash / artifact digest are placeholders. An 'unknown' identity can
therefore never masquerade as a traced one.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base

# A real artifact digest is 64 lowercase hex chars; a real git commit hash is
# 7..40 hex chars. Anything else (including the 'unknown' placeholder written by
# revision 0007) cannot be claimed as verified identity.
_VERIFIED_IDENTITY_RULE = (
    "identity_verification <> 'VERIFIED' OR ("
    "plugin_artifact_sha256 ~ '^[0-9a-f]{64}$' "
    "AND strategy_repo_commit_hash ~ '^[0-9a-f]{7,40}$' "
    "AND contract_version <> 'unknown')"
)


class StrategyRun(Base):
    __tablename__ = "strategy_run"
    __table_args__ = (
        CheckConstraint(
            "identity_verification in ('VERIFIED', 'UNVERIFIED')",
            name="identity_verification_domain",
        ),
        CheckConstraint(text(_VERIFIED_IDENTITY_RULE), name="verified_identity_is_real"),
        CheckConstraint(
            "(experiment_id IS NULL AND variant_id IS NULL) OR "
            "(experiment_id IS NOT NULL AND variant_id IS NOT NULL)",
            name="experiment_variant_pair",
        ),
        ForeignKeyConstraint(
            ["experiment_id", "variant_id"],
            [
                f"{STRATEGY_LAB_SCHEMA}.experiment_variant_definition.experiment_id",
                f"{STRATEGY_LAB_SCHEMA}.experiment_variant_definition.variant_id",
            ],
            name="fk_strategy_run_experiment_variant_definition",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_strategy_run_experiment_started",
            "experiment_id",
            "started_at",
            "strategy_run_id",
        ),
        Index(
            "ix_strategy_run_variant_started",
            "variant_id",
            "started_at",
            "strategy_run_id",
        ),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": "Immutable StrategyRun identity + Signal Dataset publication record.",
        },
    )

    strategy_run_id: Mapped[str] = mapped_column(Text, primary_key=True)

    # Experiment / variant lineage (nullable: a run may be ad-hoc)
    experiment_id: Mapped[str | None] = mapped_column(Text)
    variant_id: Mapped[str | None] = mapped_column(Text)

    # Plugin source identity
    plugin_id: Mapped[str] = mapped_column(Text, nullable=False)
    plugin_version: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_repo_commit_hash: Mapped[str] = mapped_column(Text, nullable=False)
    plugin_artifact_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    contract_version: Mapped[str] = mapped_column(Text, nullable=False)
    # UNVERIFIED is the default: a run must earn VERIFIED by pointing at a real
    # commit and a real built artifact digest (see _VERIFIED_IDENTITY_RULE).
    identity_verification: Mapped[str] = mapped_column(
        Text, nullable=False, default="UNVERIFIED", server_default="UNVERIFIED"
    )

    # Parameters / experiment config
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    param_schema_version: Mapped[str | None] = mapped_column(Text)
    random_seed: Mapped[int | None] = mapped_column(BigInteger)
    # The research sample this run consumed. NULL for a legacy static run; a
    # UUID for a run driven by a published UniverseDataset. The ``universe``
    # JSON below carries the full frozen manifest (definition identity, hash,
    # listing union, tag), so readers that only know the JSON keep working.
    universe_dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{STRATEGY_LAB_SCHEMA}.universe_dataset.universe_dataset_id"),
    )
    universe: Mapped[dict | None] = mapped_column(JSONB)
    decision_cadence: Mapped[str | None] = mapped_column(Text)
    resolution: Mapped[str | None] = mapped_column(Text)
    price_convention: Mapped[str | None] = mapped_column(Text)
    backtest_runtime_version: Mapped[str | None] = mapped_column(Text)

    # Input evidence (list of five-field fingerprints)
    input_fingerprints: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    # Published Signal Dataset identity (immutable once COMPLETED)
    signal_dataset_schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    signal_dataset_content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    signal_dataset_row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    signal_dataset_ordering: Mapped[str | None] = mapped_column(Text)

    # Lifecycle
    status: Mapped[str] = mapped_column(Text, nullable=False, default="RUNNING")
    failure_reason: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[dict | None] = mapped_column(JSONB)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
