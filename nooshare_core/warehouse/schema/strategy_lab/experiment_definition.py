"""Immutable Strategy-owned Experiment definition (Warehouse physical model).

Logical owner: nooshare-strategy. Physical ORM / DDL authority: nooshare-warehouse.
The definition describes a research question and comparison boundary, never a run.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import STRATEGY_LAB_SCHEMA, Base


class ExperimentDefinition(Base):
    __tablename__ = "experiment_definition"
    __table_args__ = (
        UniqueConstraint(
            "experiment_key", name="uq_experiment_definition_experiment_key"
        ),
        CheckConstraint(
            "btrim(experiment_id) <> ''", name="experiment_id_nonblank"
        ),
        CheckConstraint(
            "btrim(experiment_key) <> ''", name="experiment_key_nonblank"
        ),
        CheckConstraint("btrim(name) <> ''", name="name_nonblank"),
        CheckConstraint(
            "btrim(research_question) <> ''", name="research_question_nonblank"
        ),
        CheckConstraint("btrim(hypothesis) <> ''", name="hypothesis_nonblank"),
        CheckConstraint(
            "jsonb_typeof(comparison_dimensions) = 'array'",
            name="comparison_dimensions_array",
        ),
        CheckConstraint(
            "jsonb_typeof(research_scope) = 'object'",
            name="research_scope_object",
        ),
        CheckConstraint(
            "btrim(definition_version) <> ''", name="definition_version_nonblank"
        ),
        CheckConstraint(
            "btrim(created_source) <> ''", name="created_source_nonblank"
        ),
        {
            "schema": STRATEGY_LAB_SCHEMA,
            "comment": (
                "Immutable Strategy-owned research question and comparison boundary. "
                "Not a run or execution configuration."
            ),
        },
    )

    experiment_id: Mapped[str] = mapped_column(Text, primary_key=True)
    experiment_key: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    research_question: Mapped[str] = mapped_column(Text, nullable=False)
    hypothesis: Mapped[str] = mapped_column(Text, nullable=False)
    comparison_dimensions: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    research_scope: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    definition_version: Mapped[str] = mapped_column(Text, nullable=False)
    created_source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
