"""Small value objects for immutable Experiment / Variant definitions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any


def _required(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


@dataclass(frozen=True)
class ExperimentDefinition:
    experiment_id: str
    experiment_key: str
    name: str
    research_question: str
    hypothesis: str
    definition_version: str
    created_source: str
    comparison_dimensions: tuple[str, ...] = ()
    research_scope: dict[str, Any] | None = None
    description: str | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in (
            "experiment_id",
            "experiment_key",
            "name",
            "research_question",
            "hypothesis",
            "definition_version",
            "created_source",
        ):
            _required(name, getattr(self, name))
        if not isinstance(self.comparison_dimensions, tuple):
            raise ValueError("comparison_dimensions must be a tuple of strings")
        if any(not isinstance(item, str) or not item.strip() for item in self.comparison_dimensions):
            raise ValueError("comparison_dimensions must contain non-empty strings")
        scope = {} if self.research_scope is None else self.research_scope
        if not isinstance(scope, dict):
            raise ValueError("research_scope must be a JSON object")
        json.dumps(scope, ensure_ascii=False, allow_nan=False)
        object.__setattr__(self, "research_scope", scope)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "experiment_key": self.experiment_key,
            "name": self.name,
            "description": self.description,
            "research_question": self.research_question,
            "hypothesis": self.hypothesis,
            "comparison_dimensions": list(self.comparison_dimensions),
            "research_scope": self.research_scope,
            "definition_version": self.definition_version,
            "created_source": self.created_source,
            "created_at": None if self.created_at is None else self.created_at.isoformat(),
        }


@dataclass(frozen=True)
class ExperimentVariantDefinition:
    variant_id: str
    experiment_id: str
    variant_key: str
    name: str
    plugin_id: str
    plugin_version: str
    param_schema_version: str
    params: dict[str, Any]
    params_sha256: str
    change_description: str
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in (
            "variant_id",
            "experiment_id",
            "variant_key",
            "name",
            "plugin_id",
            "plugin_version",
            "param_schema_version",
            "params_sha256",
            "change_description",
        ):
            _required(name, getattr(self, name))
        if not isinstance(self.params, dict):
            raise ValueError("Variant params must be a JSON object")
        json.dumps(self.params, ensure_ascii=False, allow_nan=False)
        if len(self.params_sha256) != 64 or any(
            char not in "0123456789abcdef" for char in self.params_sha256
        ):
            raise ValueError("params_sha256 must be 64 lowercase hexadecimal characters")

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "experiment_id": self.experiment_id,
            "variant_key": self.variant_key,
            "name": self.name,
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "param_schema_version": self.param_schema_version,
            "params": self.params,
            "params_sha256": self.params_sha256,
            "change_description": self.change_description,
            "created_at": None if self.created_at is None else self.created_at.isoformat(),
        }
