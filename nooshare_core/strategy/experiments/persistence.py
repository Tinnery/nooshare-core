"""Psycopg adapter for the formal immutable Experiment / Variant tables.

This adapter writes only the new *_definition tables. It does not import or touch
the frozen Legacy Experiment / RunPackage persistence path.
"""

from __future__ import annotations

import uuid
from typing import Any, Mapping

from nooshare_core.strategy.experiments.definitions import (
    ExperimentDefinition,
    ExperimentVariantDefinition,
)
from nooshare_core.strategy.theses import catalog
from nooshare_core.strategy.theses.thesis import params_from_mapping, params_sha256
from nooshare_core.warehouse.repositories.strategy import experiment_rows


class ExperimentConflictError(RuntimeError):
    """A stable Experiment or Variant key already exists."""


class ExperimentNotFoundError(LookupError):
    """A requested formal Experiment or Variant does not exist."""


class ExperimentDefinitionIntegrityError(RuntimeError):
    """A stored Variant no longer matches the current Plugin / parameter contract."""


_EXPERIMENT_COLUMNS = (
    "experiment_id, experiment_key, name, description, research_question, "
    "hypothesis, comparison_dimensions, research_scope, definition_version, "
    "created_source, created_at"
)
_VARIANT_COLUMNS = (
    "variant_id, experiment_id, variant_key, name, plugin_id, plugin_version, "
    "param_schema_version, params, params_sha256, change_description, created_at"
)


def _experiment_row(row) -> ExperimentDefinition:
    return ExperimentDefinition(
        experiment_id=row["experiment_id"],
        experiment_key=row["experiment_key"],
        name=row["name"],
        description=row["description"],
        research_question=row["research_question"],
        hypothesis=row["hypothesis"],
        comparison_dimensions=tuple(row["comparison_dimensions"] or ()),
        research_scope=row["research_scope"],
        definition_version=row["definition_version"],
        created_source=row["created_source"],
        created_at=row["created_at"],
    )


def _variant_row(row) -> ExperimentVariantDefinition:
    return ExperimentVariantDefinition(
        variant_id=row["variant_id"],
        experiment_id=row["experiment_id"],
        variant_key=row["variant_key"],
        name=row["name"],
        plugin_id=row["plugin_id"],
        plugin_version=row["plugin_version"],
        param_schema_version=row["param_schema_version"],
        params=row["params"],
        params_sha256=row["params_sha256"],
        change_description=row["change_description"],
        created_at=row["created_at"],
    )


def _verify_variant(definition: ExperimentVariantDefinition) -> None:
    try:
        spec = catalog.resolve(definition.plugin_id)
        if spec.plugin_version != definition.plugin_version:
            raise ExperimentDefinitionIntegrityError(
                "stored Variant Plugin version does not match the current Thesis Catalog"
            )
        if catalog.params_schema_version(spec.params_type) != definition.param_schema_version:
            raise ExperimentDefinitionIntegrityError(
                "stored Variant parameter schema does not match the current Thesis Catalog"
            )
        typed = params_from_mapping(spec.params_type, definition.params)
        canonical = typed.canonical()
        if canonical != definition.params:
            raise ExperimentDefinitionIntegrityError(
                "stored Variant parameters are not in canonical normalized form"
            )
        if params_sha256(canonical) != definition.params_sha256:
            raise ExperimentDefinitionIntegrityError(
                "stored Variant params_sha256 does not match its canonical parameters"
            )
    except ExperimentDefinitionIntegrityError:
        raise
    except (TypeError, ValueError) as exc:
        raise ExperimentDefinitionIntegrityError(
            f"stored Variant cannot be validated against its Plugin: {exc}"
        ) from exc


def create_experiment(
    db_url: str,
    *,
    experiment_key: str,
    name: str,
    research_question: str,
    hypothesis: str,
    description: str | None = None,
    comparison_dimensions: tuple[str, ...] = (),
    research_scope: dict[str, Any] | None = None,
    definition_version: str = "1",
    created_source: str = "nooshare-strategy",
) -> ExperimentDefinition:
    """Insert a new immutable Experiment definition."""
    definition = ExperimentDefinition(
        experiment_id=str(uuid.uuid4()),
        experiment_key=experiment_key,
        name=name,
        description=description,
        research_question=research_question,
        hypothesis=hypothesis,
        comparison_dimensions=comparison_dimensions,
        research_scope=research_scope or {},
        definition_version=definition_version,
        created_source=created_source,
    )
    row = experiment_rows.insert_experiment_row(
        db_url,
        experiment_id=definition.experiment_id,
        experiment_key=definition.experiment_key,
        name=definition.name,
        description=definition.description,
        research_question=definition.research_question,
        hypothesis=definition.hypothesis,
        comparison_dimensions=definition.comparison_dimensions,
        research_scope=definition.research_scope,
        definition_version=definition.definition_version,
        created_source=definition.created_source,
    )
    if row is None:
        raise ExperimentConflictError(
            f"experiment_key {experiment_key!r} already exists"
        )
    return _experiment_row(row)


def list_experiments(
    db_url: str, *, limit: int = 100, offset: int = 0
) -> tuple[ExperimentDefinition, ...]:
    if not 1 <= limit <= 1000 or offset < 0:
        raise ValueError("limit must be 1..1000 and offset must be >= 0")
    rows = experiment_rows.list_experiment_rows(db_url, limit=limit, offset=offset)
    return tuple(_experiment_row(row) for row in rows)


def get_experiment(db_url: str, experiment_id: str) -> ExperimentDefinition:
    row = experiment_rows.get_experiment_row(db_url, experiment_id)
    if row is None:
        raise ExperimentNotFoundError(f"experiment {experiment_id!r} not found")
    return _experiment_row(row)


def create_experiment_variant(
    db_url: str,
    *,
    experiment_id: str,
    variant_key: str,
    name: str,
    plugin_id: str,
    params: Mapping[str, Any],
    change_description: str,
) -> ExperimentVariantDefinition:
    """Create a Variant from the catalogued Plugin and its canonical params."""
    spec = catalog.resolve(plugin_id)
    typed = params_from_mapping(spec.params_type, dict(params))
    canonical = typed.canonical()
    definition = ExperimentVariantDefinition(
        variant_id=str(uuid.uuid4()),
        experiment_id=experiment_id,
        variant_key=variant_key,
        name=name,
        plugin_id=spec.plugin_id,
        plugin_version=spec.plugin_version,
        param_schema_version=typed.schema_version,
        params=canonical,
        params_sha256=params_sha256(canonical),
        change_description=change_description,
    )
    status, row = experiment_rows.insert_experiment_variant_row(
        db_url,
        variant_id=definition.variant_id,
        experiment_id=definition.experiment_id,
        variant_key=definition.variant_key,
        name=definition.name,
        plugin_id=definition.plugin_id,
        plugin_version=definition.plugin_version,
        param_schema_version=definition.param_schema_version,
        params=definition.params,
        params_sha256=definition.params_sha256,
        change_description=definition.change_description,
    )
    if status == "missing_parent":
        raise ExperimentNotFoundError(
            f"parent experiment {experiment_id!r} not found"
        )
    if status == "conflict" or row is None:
        raise ExperimentConflictError(
            f"variant_key {variant_key!r} already exists in experiment {experiment_id!r}"
        )
    created = _variant_row(row)
    _verify_variant(created)
    return created


def get_experiment_variant(
    db_url: str, variant_id: str
) -> ExperimentVariantDefinition:
    row = experiment_rows.get_experiment_variant_row(db_url, variant_id)
    if row is None:
        raise ExperimentNotFoundError(f"variant {variant_id!r} not found")
    definition = _variant_row(row)
    _verify_variant(definition)
    return definition


def list_experiment_variants(
    db_url: str, experiment_id: str
) -> tuple[ExperimentVariantDefinition, ...]:
    rows = experiment_rows.list_experiment_variant_rows(db_url, experiment_id)
    if rows is None:
        raise ExperimentNotFoundError(f"experiment {experiment_id!r} not found")
    definitions = tuple(_variant_row(row) for row in rows)
    for definition in definitions:
        _verify_variant(definition)
    return definitions


__all__ = [
    "ExperimentConflictError",
    "ExperimentDefinitionIntegrityError",
    "ExperimentNotFoundError",
    "create_experiment",
    "create_experiment_variant",
    "get_experiment",
    "get_experiment_variant",
    "list_experiment_variants",
    "list_experiments",
]
