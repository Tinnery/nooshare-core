"""Immutable Strategy-owned ExperimentVariant definition.

A Variant freezes one catalog Plugin identity and one canonical parameter snapshot.
The composite unique key is the parent target for StrategyRun's paired identity FK.
"""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base


class ExperimentVariantDefinition(Base):
    __tablename__ = "experiment_variant_definition"
    __table_args__ = (
        UniqueConstraint(
            "experiment_id",
            "variant_key",
            name="uq_experiment_variant_definition_experiment_variant_key",
        ),
        UniqueConstraint(
            "experiment_id",
            "variant_id",
            name="uq_experiment_variant_definition_experiment_variant_id",
        ),
        CheckConstraint(
            "btrim(variant_id) <> ''", name="variant_id_nonblank"
        ),
        CheckConstraint(
            "btrim(experiment_id) <> ''", name="experiment_id_nonblank"
        ),
        CheckConstraint(
            "btrim(variant_key) <> ''", name="variant_key_nonblank"
        ),
        CheckConstraint("btrim(name) <> ''", name="name_nonblank"),
        CheckConstraint("btrim(plugin_id) <> ''", name="plugin_id_nonblank"),
        CheckConstraint(
            "btrim(plugin_version) <> ''", name="plugin_version_nonblank"
        ),
        CheckConstraint(
            "btrim(param_schema_version) <> ''",
            name="param_schema_version_nonblank",
        ),
        CheckConstraint("jsonb_typeof(params) = 'object'", name="params_object"),
        CheckConstraint(
            "params_sha256 ~ '^[0-9a-f]{64}$'", name="params_sha256_hex64"
        ),
        CheckConstraint(
            "btrim(change_description) <> ''",
            name="change_description_nonblank",
        ),
        Index(
            "ix_experiment_variant_definition_experiment_id", "experiment_id"
        ),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": (
                "Immutable Experiment child: exact Plugin identity, parameter schema, "
                "canonical parameter object and SHA-256."
            ),
        },
    )

    variant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    experiment_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey(
            f"{STRATEGY_LAB_SCHEMA}.experiment_definition.experiment_id",
            ondelete="RESTRICT",
            name="fk_exp_variant_experiment",
        ),
        nullable=False,
    )
    variant_key: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    plugin_id: Mapped[str] = mapped_column(Text, nullable=False)
    plugin_version: Mapped[str] = mapped_column(Text, nullable=False)
    param_schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    params_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    change_description: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
