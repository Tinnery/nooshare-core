"""Versioned ResearchPlan contract (R2.1 / D7).

A ResearchPlan is the frozen, versioned statement of what an Experiment holds
constant (Common Conditions) and what a Variant is allowed to change
(Controlled Variables). It exists so that two runs can be compared by contract
instead of by inspection, and so a historical run can be re-verified without
reading the mutable Experiment row it was created from.

Contract rules implemented here (Design Phase 2 §R2.1):

* one explicit ``schema_version``; an unknown version is rejected, never coerced;
* strict field validation — unknown fields, wrong types, non-finite numbers and
  silent ``None``-for-omitted substitutions are all rejected (fail-closed);
* one canonical JSON representation (sorted keys, no whitespace, UTF-8
  preserved, ``allow_nan=False``) and one SHA-256 over it;
* the digest covers the schema version, every common condition and every
  controlled-variable declaration — the field list is enumerated by
  ``ResearchPlan.digest_fields()`` and is mechanically varied in tests;
* defaults apply only to fields that declare one, and a declared default is
  materialized into the canonical form so the digest is over resolved content;
* legacy free-form ``research_scope`` is classified, never rewritten: it yields
  an explicit identity-completeness verdict instead of a fabricated plan.

This module owns no database access and no comparison semantics; see
``experiments/comparison.py`` (four-state validation) and
``experiments/identity.py`` (persisted readback).
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping, Sequence

RESEARCH_PLAN_SCHEMA_VERSION = "1"
"""The only ResearchPlan schema version this checkout can parse and produce."""

SUPPORTED_RESEARCH_PLAN_SCHEMA_VERSIONS = (RESEARCH_PLAN_SCHEMA_VERSION,)

_TEMPORAL_SEMANTICS = ("valid_time",)
_MATURITY_RULES = ("trading_days_per_horizon",)
_REFERENCE_PRICE_RULES = ("decision_close", "next_open")
_EVALUATION_PATHS = ("signal_evaluation", "portfolio_backtest")

# Identity completeness verdicts. A run whose plan cannot be fully resolved is
# not comparable, and the reason is stated instead of being papered over.
IDENTITY_COMPLETE = "COMPLETE"
IDENTITY_INCOMPLETE_NO_EXPERIMENT = "INCOMPLETE_NO_EXPERIMENT"
IDENTITY_INCOMPLETE_LEGACY_SCOPE = "INCOMPLETE_LEGACY_RESEARCH_SCOPE"
IDENTITY_INCOMPLETE_MISSING_FIELDS = "INCOMPLETE_MISSING_PLAN_FIELDS"


class ResearchPlanError(ValueError):
    """A ResearchPlan contract violation (construction, parsing or resolution)."""


class UnknownFieldError(ResearchPlanError):
    """A mapping carried a field the declared schema does not define."""


class SchemaVersionError(ResearchPlanError):
    """The declared schema version is absent or not supported by this checkout."""


def canonical_json(value: Any) -> str:
    """The one canonical serialization the ResearchPlan digest is taken over.

    Sorted keys, no insignificant whitespace, UTF-8 preserved, and NaN/Infinity
    rejected so a non-finite number can never enter an identity.
    """
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _parse_date(value: Any, context: str) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ResearchPlanError(f"{context} must be an ISO-8601 date string, got {type(value).__name__}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ResearchPlanError(f"{context} is not an ISO-8601 date: {value!r}") from exc


def _parse_int(value: Any, context: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            raise ResearchPlanError(
                f"{context} must be an integer, got a float ({value!r}); "
                "numeric representation is part of the contract"
            )
        raise ResearchPlanError(f"{context} must be an integer, got {type(value).__name__}")
    if minimum is not None and value < minimum:
        raise ResearchPlanError(f"{context} must be >= {minimum}, got {value}")
    return value


def _parse_str(value: Any, context: str, *, allowed: Sequence[str] | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResearchPlanError(f"{context} must be a non-empty string")
    if allowed is not None and value not in allowed:
        raise ResearchPlanError(f"{context} must be one of {tuple(allowed)}, got {value!r}")
    return value


def _parse_sha256(value: Any, context: str) -> str:
    if not _is_sha256(value):
        raise ResearchPlanError(f"{context} must be 64 lowercase hexadecimal characters, got {value!r}")
    return value


def _reject_unknown(raw: Mapping[str, Any], known: Sequence[str], context: str) -> None:
    unknown = sorted(key for key in raw if key not in known)
    if unknown:
        raise UnknownFieldError(f"{context}: unknown field(s) {unknown}; the contract is closed")


def _finite_numbers(value: Any, context: str) -> None:
    """Reject NaN/Infinity anywhere in a payload before it can reach a digest."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ResearchPlanError(f"{context} contains a non-finite number {value!r}")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            _finite_numbers(item, f"{context}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _finite_numbers(item, f"{context}[{index}]")


@dataclass(frozen=True)
class ResearchIdentity:
    """Who is asking, and what would falsify the answer."""

    experiment_id: str
    research_question: str
    hypothesis: str
    definition_version: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ResearchIdentity:
        _reject_unknown(raw, ("experiment_id", "research_question", "hypothesis",
                              "definition_version"), "research")
        return cls(
            experiment_id=_parse_str(raw["experiment_id"], "research.experiment_id"),
            research_question=_parse_str(raw["research_question"], "research.research_question"),
            hypothesis=_parse_str(raw["hypothesis"], "research.hypothesis"),
            definition_version=_parse_str(raw["definition_version"], "research.definition_version"),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "definition_version": self.definition_version,
            "experiment_id": self.experiment_id,
            "hypothesis": self.hypothesis,
            "research_question": self.research_question,
        }


@dataclass(frozen=True)
class UniverseContract:
    """The frozen stock pool: definition, version, published dataset, content hash."""

    definition_id: str
    definition_version: str
    dataset_id: str
    content_hash: str
    temporal_semantics: str = "valid_time"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> UniverseContract:
        _reject_unknown(raw, ("definition_id", "definition_version", "dataset_id",
                              "content_hash", "temporal_semantics"), "universe")
        semantics = raw.get("temporal_semantics", "valid_time")
        return cls(
            definition_id=_parse_str(raw["definition_id"], "universe.definition_id"),
            definition_version=_parse_str(raw["definition_version"], "universe.definition_version"),
            dataset_id=_parse_str(raw["dataset_id"], "universe.dataset_id"),
            content_hash=_parse_sha256(raw["content_hash"], "universe.content_hash"),
            temporal_semantics=_parse_str(semantics, "universe.temporal_semantics",
                                          allowed=_TEMPORAL_SEMANTICS),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "content_hash": self.content_hash,
            "dataset_id": self.dataset_id,
            "definition_id": self.definition_id,
            "definition_version": self.definition_version,
            "temporal_semantics": self.temporal_semantics,
        }


@dataclass(frozen=True)
class DateScopeContract:
    """Signal window, warmup, and the observation/maturity window of the labels."""

    signal_start: date
    signal_end: date
    warmup_days: int
    maturity_rule: str
    maturity_horizons: tuple[int, ...]
    observation_start: date | None = None
    observation_end: date | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> DateScopeContract:
        _reject_unknown(raw, ("signal_start", "signal_end", "warmup_days", "maturity_rule",
                              "maturity_horizons", "observation_start", "observation_end"),
                        "date_scope")
        start = _parse_date(raw["signal_start"], "date_scope.signal_start")
        end = _parse_date(raw["signal_end"], "date_scope.signal_end")
        if end < start:
            raise ResearchPlanError(
                f"date_scope.signal_end {end} is before signal_start {start}"
            )
        horizons = raw["maturity_horizons"]
        if not isinstance(horizons, (list, tuple)) or not horizons:
            raise ResearchPlanError("date_scope.maturity_horizons must be a non-empty list")
        parsed = tuple(
            _parse_int(item, f"date_scope.maturity_horizons[{i}]", minimum=1)
            for i, item in enumerate(horizons)
        )
        observation_start = raw.get("observation_start")
        observation_end = raw.get("observation_end")
        if (observation_start is None) != (observation_end is None):
            raise ResearchPlanError(
                "date_scope.observation_start and observation_end must be declared together; "
                "an omitted bound is not a null bound"
            )
        obs_start = (None if observation_start is None
                     else _parse_date(observation_start, "date_scope.observation_start"))
        obs_end = (None if observation_end is None
                   else _parse_date(observation_end, "date_scope.observation_end"))
        if obs_start is not None and obs_end is not None and obs_end < obs_start:
            raise ResearchPlanError(
                f"date_scope.observation_end {obs_end} is before observation_start {obs_start}"
            )
        return cls(
            signal_start=start,
            signal_end=end,
            warmup_days=_parse_int(raw["warmup_days"], "date_scope.warmup_days", minimum=0),
            maturity_rule=_parse_str(raw["maturity_rule"], "date_scope.maturity_rule",
                                     allowed=_MATURITY_RULES),
            maturity_horizons=parsed,
            observation_start=obs_start,
            observation_end=obs_end,
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "maturity_horizons": list(self.maturity_horizons),
            "maturity_rule": self.maturity_rule,
            "observation_end": None if self.observation_end is None else self.observation_end.isoformat(),
            "observation_start": None if self.observation_start is None else self.observation_start.isoformat(),
            "signal_end": self.signal_end.isoformat(),
            "signal_start": self.signal_start.isoformat(),
            "warmup_days": self.warmup_days,
        }


@dataclass(frozen=True)
class MarketDataProduct:
    """One research input product identity: what, which adjustment, which bytes."""

    product: str
    identity: str
    adjustment_method: str | None = None
    range_start: date | None = None
    range_end: date | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], context: str) -> MarketDataProduct:
        _reject_unknown(raw, ("product", "identity", "adjustment_method",
                              "range_start", "range_end"), context)
        method = raw.get("adjustment_method")
        range_start = raw.get("range_start")
        range_end = raw.get("range_end")
        if (range_start is None) != (range_end is None):
            raise ResearchPlanError(
                f"{context}.range_start and range_end must be declared together"
            )
        return cls(
            product=_parse_str(raw["product"], f"{context}.product"),
            identity=_parse_sha256(raw["identity"], f"{context}.identity"),
            adjustment_method=(None if method is None
                               else _parse_str(method, f"{context}.adjustment_method")),
            range_start=None if range_start is None else _parse_date(range_start, f"{context}.range_start"),
            range_end=None if range_end is None else _parse_date(range_end, f"{context}.range_end"),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "adjustment_method": self.adjustment_method,
            "identity": self.identity,
            "product": self.product,
            "range_end": None if self.range_end is None else self.range_end.isoformat(),
            "range_start": None if self.range_start is None else self.range_start.isoformat(),
        }


@dataclass(frozen=True)
class FeatureContract:
    """A feature the plan consumes, and the published product it is read from.

    ``product`` is the feature product whose input fingerprint this contract
    governs (``indicators.listing_zscore``); ``input_products`` are the upstream
    market products that feature is computed from. Keeping the two apart is what
    lets a comparison attribute a *derived* fingerprint to a controlled variable
    instead of mistaking it for a common raw input.
    """

    name: str
    formula_version: str
    period: int
    product: str
    input_products: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], context: str) -> FeatureContract:
        _reject_unknown(raw, ("name", "formula_version", "period", "product",
                              "input_products"), context)
        products = raw.get("input_products", ())
        if not isinstance(products, (list, tuple)):
            raise ResearchPlanError(f"{context}.input_products must be a list of product names")
        return cls(
            name=_parse_str(raw["name"], f"{context}.name"),
            formula_version=_parse_str(raw["formula_version"], f"{context}.formula_version"),
            period=_parse_int(raw["period"], f"{context}.period", minimum=1),
            product=_parse_str(raw["product"], f"{context}.product"),
            input_products=tuple(
                _parse_str(item, f"{context}.input_products[{i}]") for i, item in enumerate(products)
            ),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "formula_version": self.formula_version,
            "input_products": list(self.input_products),
            "name": self.name,
            "period": self.period,
            "product": self.product,
        }


@dataclass(frozen=True)
class ResearchPolicyContract:
    """An explicitly versioned research policy identity (ST / suspension / new listing).

    Policies are never defaulted: a plan either names a versioned policy or the
    run is identity-incomplete, because an undeclared filter is exactly the
    silent exclusion the contract exists to prevent.
    """

    layer: str
    policy_id: str
    policy_version: str
    policy_sha256: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ResearchPolicyContract:
        _reject_unknown(raw, ("layer", "policy_id", "policy_version", "policy_sha256"),
                        "research_policy")
        return cls(
            layer=_parse_str(raw["layer"], "research_policy.layer"),
            policy_id=_parse_str(raw["policy_id"], "research_policy.policy_id"),
            policy_version=_parse_str(raw["policy_version"], "research_policy.policy_version"),
            policy_sha256=_parse_sha256(raw["policy_sha256"], "research_policy.policy_sha256"),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "policy_id": self.policy_id,
            "policy_sha256": self.policy_sha256,
            "policy_version": self.policy_version,
        }


@dataclass(frozen=True)
class EvaluationPathContract:
    """One evaluation path's own configuration identity.

    Signal Evaluation and Portfolio Backtest keep separate identities; neither
    substitutes for the other, and their configurations are never merged into a
    single common condition (Design Phase 2 §R2.3 item 4).
    """

    path: str
    config_sha256: str
    horizons: tuple[int, ...] = ()
    reference_price: str | None = None
    maturity_rule: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], context: str) -> EvaluationPathContract:
        _reject_unknown(raw, ("path", "config_sha256", "horizons", "reference_price",
                              "maturity_rule"), context)
        path = _parse_str(raw["path"], f"{context}.path", allowed=_EVALUATION_PATHS)
        horizons = raw.get("horizons", ())
        if not isinstance(horizons, (list, tuple)):
            raise ResearchPlanError(f"{context}.horizons must be a list of integers")
        reference = raw.get("reference_price")
        maturity = raw.get("maturity_rule")
        if path == "signal_evaluation":
            if reference is None or maturity is None:
                raise ResearchPlanError(
                    f"{context}: signal_evaluation must declare reference_price and maturity_rule"
                )
        return cls(
            path=path,
            config_sha256=_parse_sha256(raw["config_sha256"], f"{context}.config_sha256"),
            horizons=tuple(
                _parse_int(item, f"{context}.horizons[{i}]", minimum=1)
                for i, item in enumerate(horizons)
            ),
            reference_price=(None if reference is None
                             else _parse_str(reference, f"{context}.reference_price",
                                             allowed=_REFERENCE_PRICE_RULES)),
            maturity_rule=(None if maturity is None
                           else _parse_str(maturity, f"{context}.maturity_rule",
                                           allowed=_MATURITY_RULES)),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "config_sha256": self.config_sha256,
            "horizons": list(self.horizons),
            "maturity_rule": self.maturity_rule,
            "path": self.path,
            "reference_price": self.reference_price,
        }


@dataclass(frozen=True)
class EvaluationContract:
    """Which evaluation paths this plan declares, each with its own identity."""

    paths: tuple[EvaluationPathContract, ...]

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> EvaluationContract:
        _reject_unknown(raw, ("paths",), "evaluation")
        entries = raw["paths"]
        if not isinstance(entries, (list, tuple)) or not entries:
            raise ResearchPlanError("evaluation.paths must be a non-empty list")
        parsed = tuple(
            EvaluationPathContract.from_mapping(entry, f"evaluation.paths[{i}]")
            for i, entry in enumerate(entries)
        )
        seen: dict[str, int] = {}
        for item in parsed:
            seen[item.path] = seen.get(item.path, 0) + 1
        duplicated = sorted(name for name, count in seen.items() if count > 1)
        if duplicated:
            raise ResearchPlanError(
                f"evaluation.paths declares {duplicated} more than once; a path has one identity"
            )
        return cls(paths=parsed)

    def canonical(self) -> dict[str, Any]:
        return {"paths": [item.canonical() for item in self.paths]}

    def path(self, name: str) -> EvaluationPathContract | None:
        for item in self.paths:
            if item.path == name:
                return item
        return None


@dataclass(frozen=True)
class ValidationContract:
    """Train / verification / holdout split and the declared testing strategy."""

    train_start: date
    train_end: date
    verification_start: date
    verification_end: date
    holdout_start: date
    holdout_end: date
    multiple_testing_strategy: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ValidationContract:
        _reject_unknown(raw, ("train_start", "train_end", "verification_start",
                              "verification_end", "holdout_start", "holdout_end",
                              "multiple_testing_strategy"), "validation")
        parsed = {
            name: _parse_date(raw[name], f"validation.{name}")
            for name in ("train_start", "train_end", "verification_start",
                         "verification_end", "holdout_start", "holdout_end")
        }
        for first, second in (("train_start", "train_end"),
                              ("verification_start", "verification_end"),
                              ("holdout_start", "holdout_end")):
            if parsed[second] < parsed[first]:
                raise ResearchPlanError(
                    f"validation.{second} {parsed[second]} is before {first} {parsed[first]}"
                )
        if parsed["verification_start"] < parsed["train_end"]:
            raise ResearchPlanError(
                "validation.verification_start must not precede train_end; "
                "overlapping splits leak the training period into verification"
            )
        if parsed["holdout_start"] < parsed["verification_end"]:
            raise ResearchPlanError(
                "validation.holdout_start must not precede verification_end; "
                "overlapping splits leak verification into the holdout"
            )
        return cls(
            multiple_testing_strategy=_parse_str(
                raw["multiple_testing_strategy"], "validation.multiple_testing_strategy"
            ),
            **parsed,
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "holdout_end": self.holdout_end.isoformat(),
            "holdout_start": self.holdout_start.isoformat(),
            "multiple_testing_strategy": self.multiple_testing_strategy,
            "train_end": self.train_end.isoformat(),
            "train_start": self.train_start.isoformat(),
            "verification_end": self.verification_end.isoformat(),
            "verification_start": self.verification_start.isoformat(),
        }


@dataclass(frozen=True)
class ControlledVariable:
    """One research factor a Variant may change, with its legal value domain.

    ``field_path`` addresses the plan field the variable controls
    (``"features[].period"`` style), so the comparison validator can decide
    whether an observed difference is declared or forbidden without hardcoding
    a per-field policy.
    """

    name: str
    field_path: str
    allowed_values: tuple[Any, ...]

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], context: str) -> ControlledVariable:
        _reject_unknown(raw, ("name", "field_path", "allowed_values"), context)
        values = raw["allowed_values"]
        if not isinstance(values, (list, tuple)) or not values:
            raise ResearchPlanError(
                f"{context}.allowed_values must be a non-empty list; an open-ended "
                "controlled variable is not a controlled variable"
            )
        _finite_numbers(values, f"{context}.allowed_values")
        normalized: list[Any] = []
        for item in values:
            if isinstance(item, bool) or not isinstance(item, (str, int, float)):
                raise ResearchPlanError(
                    f"{context}.allowed_values entries must be scalar strings or numbers"
                )
            normalized.append(item)
        if len({canonical_json(item) for item in normalized}) != len(normalized):
            raise ResearchPlanError(f"{context}.allowed_values contains duplicates")
        return cls(
            name=_parse_str(raw["name"], f"{context}.name"),
            field_path=_parse_str(raw["field_path"], f"{context}.field_path"),
            allowed_values=tuple(normalized),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "allowed_values": list(self.allowed_values),
            "field_path": self.field_path,
            "name": self.name,
        }

    def permits(self, value: Any) -> bool:
        return any(canonical_json(value) == canonical_json(item) for item in self.allowed_values)


@dataclass(frozen=True)
class ComparisonContract:
    """The declared controlled variables — everything else is a common condition."""

    controlled_variables: tuple[ControlledVariable, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ComparisonContract:
        _reject_unknown(raw, ("controlled_variables",), "comparison")
        entries = raw.get("controlled_variables", ())
        if not isinstance(entries, (list, tuple)):
            raise ResearchPlanError("comparison.controlled_variables must be a list")
        parsed = tuple(
            ControlledVariable.from_mapping(entry, f"comparison.controlled_variables[{i}]")
            for i, entry in enumerate(entries)
        )
        names = [item.name for item in parsed]
        if len(set(names)) != len(names):
            raise ResearchPlanError("comparison.controlled_variables contains duplicate names")
        paths = [item.field_path for item in parsed]
        if len(set(paths)) != len(paths):
            raise ResearchPlanError("comparison.controlled_variables contains duplicate field paths")
        return cls(controlled_variables=parsed)

    def canonical(self) -> dict[str, Any]:
        return {"controlled_variables": [item.canonical() for item in self.controlled_variables]}

    def by_name(self, name: str) -> ControlledVariable | None:
        for item in self.controlled_variables:
            if item.name == name:
                return item
        return None


@dataclass(frozen=True)
class ResearchPlan:
    """A resolved, immutable ResearchPlan contract.

    ``research_policy`` is optional only in the sense that a plan may be
    resolved without one; when it is absent the plan reports an identity gap
    and is not comparable, because an undeclared ST/suspension policy is an
    unstated filter on the research population.
    """

    schema_version: str
    research: ResearchIdentity
    universe: UniverseContract
    date_scope: DateScopeContract
    market_data: tuple[MarketDataProduct, ...]
    features: tuple[FeatureContract, ...]
    evaluation: EvaluationContract
    validation: ValidationContract
    comparison: ComparisonContract
    research_policy: ResearchPolicyContract | None = None
    strategy_identity: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version not in SUPPORTED_RESEARCH_PLAN_SCHEMA_VERSIONS:
            raise SchemaVersionError(
                f"research_plan schema_version {self.schema_version!r} is not supported; "
                f"this checkout parses {SUPPORTED_RESEARCH_PLAN_SCHEMA_VERSIONS}"
            )
        if not self.market_data:
            raise ResearchPlanError("market_data must declare at least one research input product")
        if not self.features:
            raise ResearchPlanError("features must declare at least one feature contract")
        products = [item.product for item in self.market_data]
        if len(set(products)) != len(products):
            raise ResearchPlanError("market_data declares the same product twice")
        for feature in self.features:
            for product in feature.input_products:
                if product not in products:
                    raise ResearchPlanError(
                        f"features[{feature.name!r}] references input product {product!r} "
                        "that market_data does not declare"
                    )
        identity = dict(self.strategy_identity)
        for key, value in identity.items():
            if not isinstance(key, str) or not key.strip():
                raise ResearchPlanError("strategy_identity keys must be non-empty strings")
            if not isinstance(value, str) or not value.strip():
                raise ResearchPlanError(f"strategy_identity[{key!r}] must be a non-empty string")
        object.__setattr__(self, "strategy_identity", identity)

    # ---------------------------------------------------------------- parsing

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ResearchPlan:
        """Parse and validate a plan mapping. Unknown fields and versions fail closed."""
        if not isinstance(raw, Mapping):
            raise ResearchPlanError(
                f"a ResearchPlan must be a JSON object, got {type(raw).__name__}"
            )
        _finite_numbers(raw, "research_plan")
        _reject_unknown(raw, ("schema_version", "research", "universe", "date_scope",
                              "market_data", "features", "research_policy", "evaluation",
                              "validation", "comparison", "strategy_identity"), "research_plan")
        if "schema_version" not in raw:
            raise SchemaVersionError(
                "research_plan.schema_version is required; an unversioned plan has no contract"
            )
        version = raw["schema_version"]
        if not isinstance(version, str):
            raise SchemaVersionError(
                f"research_plan.schema_version must be a string, got {type(version).__name__}"
            )
        if version not in SUPPORTED_RESEARCH_PLAN_SCHEMA_VERSIONS:
            raise SchemaVersionError(
                f"research_plan schema_version {version!r} is not supported; "
                f"this checkout parses {SUPPORTED_RESEARCH_PLAN_SCHEMA_VERSIONS}"
            )
        policy = raw.get("research_policy")
        identity = raw.get("strategy_identity", {})
        if not isinstance(identity, Mapping):
            raise ResearchPlanError("research_plan.strategy_identity must be a JSON object")
        return cls(
            schema_version=version,
            research=ResearchIdentity.from_mapping(_require_object(raw, "research")),
            universe=UniverseContract.from_mapping(_require_object(raw, "universe")),
            date_scope=DateScopeContract.from_mapping(_require_object(raw, "date_scope")),
            market_data=_parse_list(
                raw, "market_data",
                lambda item, index: MarketDataProduct.from_mapping(item, f"market_data[{index}]"),
            ),
            features=_parse_list(
                raw, "features",
                lambda item, index: FeatureContract.from_mapping(item, f"features[{index}]"),
            ),
            evaluation=EvaluationContract.from_mapping(_require_object(raw, "evaluation")),
            validation=ValidationContract.from_mapping(_require_object(raw, "validation")),
            comparison=ComparisonContract.from_mapping(
                raw["comparison"] if "comparison" in raw else {}
            ),
            research_policy=None if policy is None
            else ResearchPolicyContract.from_mapping(_require_object(raw, "research_policy")),
            strategy_identity={str(key): value for key, value in identity.items()},
        )

    # ---------------------------------------------------------- canonical form

    def canonical(self) -> dict[str, Any]:
        """The resolved plan content the digest is taken over."""
        return {
            "comparison": self.comparison.canonical(),
            "date_scope": self.date_scope.canonical(),
            "evaluation": self.evaluation.canonical(),
            "features": [item.canonical() for item in self.features],
            "market_data": [item.canonical() for item in self.market_data],
            "research": self.research.canonical(),
            "research_policy": None if self.research_policy is None else self.research_policy.canonical(),
            "schema_version": self.schema_version,
            "strategy_identity": dict(self.strategy_identity),
            "universe": self.universe.canonical(),
            "validation": self.validation.canonical(),
        }

    def canonical_json(self) -> str:
        return canonical_json(self.canonical())

    def sha256(self) -> str:
        """ResearchPlan Hash: SHA-256 over the canonical resolved plan content.

        The digest covers the schema version, every common condition module
        (research, universe, date_scope, market_data, features, research_policy,
        evaluation, validation, strategy_identity) and the controlled-variable
        declarations. ``digest_fields()`` enumerates that set.
        """
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    @staticmethod
    def digest_fields() -> tuple[str, ...]:
        """The enumerated field set the ResearchPlan Hash covers."""
        return (
            "schema_version",
            "research.definition_version",
            "research.experiment_id",
            "research.hypothesis",
            "research.research_question",
            "universe.content_hash",
            "universe.dataset_id",
            "universe.definition_id",
            "universe.definition_version",
            "universe.temporal_semantics",
            "date_scope.maturity_horizons[]",
            "date_scope.maturity_rule",
            "date_scope.observation_end",
            "date_scope.observation_start",
            "date_scope.signal_end",
            "date_scope.signal_start",
            "date_scope.warmup_days",
            "market_data[].adjustment_method",
            "market_data[].identity",
            "market_data[].product",
            "market_data[].range_end",
            "market_data[].range_start",
            "features[].formula_version",
            "features[].input_products[]",
            "features[].name",
            "features[].period",
            "features[].product",
            "research_policy.layer",
            "research_policy.policy_id",
            "research_policy.policy_sha256",
            "research_policy.policy_version",
            "evaluation.paths[].config_sha256",
            "evaluation.paths[].horizons[]",
            "evaluation.paths[].maturity_rule",
            "evaluation.paths[].path",
            "evaluation.paths[].reference_price",
            "validation.holdout_end",
            "validation.holdout_start",
            "validation.multiple_testing_strategy",
            "validation.train_end",
            "validation.train_start",
            "validation.verification_end",
            "validation.verification_start",
            "comparison.controlled_variables[].allowed_values[]",
            "comparison.controlled_variables[].field_path",
            "comparison.controlled_variables[].name",
            "strategy_identity.*",
        )

    # ------------------------------------------------------- derived semantics

    def controlled_variable(self, name: str) -> ControlledVariable | None:
        return self.comparison.by_name(name)

    def identity_gaps(self) -> tuple[str, ...]:
        """Why this plan cannot yet anchor a formal comparison, if it cannot."""
        gaps: list[str] = []
        if self.research_policy is None:
            gaps.append("research_policy is not declared; ST/suspension filtering is unstated")
        if not self.comparison.controlled_variables:
            gaps.append("comparison declares no controlled variables; every Variant difference is forbidden")
        if self.date_scope.observation_start is None:
            gaps.append("date_scope.observation window is not declared")
        if "code_sha" not in self.strategy_identity:
            gaps.append("strategy_identity.code_sha is not declared")
        return tuple(gaps)

    def is_complete(self) -> bool:
        return not self.identity_gaps()


def _require_object(raw: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    if name not in raw:
        raise ResearchPlanError(f"research_plan.{name} is required")
    value = raw[name]
    if not isinstance(value, Mapping):
        raise ResearchPlanError(
            f"research_plan.{name} must be a JSON object, got {type(value).__name__}"
        )
    return value


def _parse_list(raw: Mapping[str, Any], name: str, parse):
    if name not in raw:
        raise ResearchPlanError(f"research_plan.{name} is required")
    entries = raw[name]
    if not isinstance(entries, (list, tuple)):
        raise ResearchPlanError(f"research_plan.{name} must be a list")
    parsed = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ResearchPlanError(
                f"research_plan.{name}[{index}] must be a JSON object, "
                f"got {type(entry).__name__}"
            )
        parsed.append(parse(entry, index))
    return tuple(parsed)


# --------------------------------------------------------------------- legacy

def classify_research_scope(scope: Mapping[str, Any] | None) -> str:
    """Classify a stored ``ExperimentDefinition.research_scope`` without rewriting it.

    ``PLAN_V1``      — the scope already carries a parseable versioned plan.
    ``FREE_FORM``    — a legacy unversioned JSON object: history is preserved and
                       the runs derived from it are identity-incomplete.
    ``ABSENT``       — no scope was ever declared.
    """
    if scope is None or not scope:
        return "ABSENT"
    if not isinstance(scope, Mapping):
        return "FREE_FORM"
    if "research_plan" in scope:
        plan = scope["research_plan"]
        if isinstance(plan, Mapping) and plan.get("schema_version") in SUPPORTED_RESEARCH_PLAN_SCHEMA_VERSIONS:
            return "PLAN_V1"
        return "FREE_FORM"
    return "FREE_FORM"


def research_plan_from_scope(scope: Mapping[str, Any] | None) -> ResearchPlan | None:
    """Resolve the versioned plan stored inside a legacy ``research_scope``.

    Returns ``None`` for free-form or absent scopes; the caller records the
    identity gap rather than inventing a plan for historical rows.
    """
    if classify_research_scope(scope) != "PLAN_V1":
        return None
    return ResearchPlan.from_mapping(scope["research_plan"])


def embed_plan_in_scope(scope: Mapping[str, Any] | None, plan: ResearchPlan) -> dict[str, Any]:
    """Return a NEW scope mapping carrying the versioned plan.

    The stored legacy scope is preserved verbatim under ``legacy`` so history is
    neither rewritten nor reinterpreted; nothing is written to the database here.
    """
    previous = dict(scope or {})
    embedded: dict[str, Any] = {"research_plan": json.loads(plan.canonical_json())}
    leftover = {key: value for key, value in previous.items() if key != "research_plan"}
    if leftover:
        embedded["legacy"] = leftover
    return embedded


def resolve_plan(
    *,
    experiment_scope: Mapping[str, Any] | None,
    run_overrides: Mapping[str, Any] | None = None,
) -> tuple[ResearchPlan | None, str]:
    """Resolve the plan governing a run, plus its identity-completeness verdict.

    A versioned plan in the Experiment scope is authoritative. ``run_overrides``
    may only supply fields the plan leaves unresolved (observation window,
    strategy code identity); an override that contradicts a declared common
    condition is rejected, because a run may not silently restate the plan.
    """
    plan = research_plan_from_scope(experiment_scope)
    if plan is None:
        if experiment_scope is None or not experiment_scope:
            return None, IDENTITY_INCOMPLETE_NO_EXPERIMENT
        return None, IDENTITY_INCOMPLETE_LEGACY_SCOPE

    if not run_overrides:
        return plan, (IDENTITY_COMPLETE if plan.is_complete() else IDENTITY_INCOMPLETE_MISSING_FIELDS)

    _reject_unknown(run_overrides, ("observation_start", "observation_end", "strategy_identity"),
                    "run_overrides")
    canonical = json.loads(plan.canonical_json())
    observation_start = run_overrides.get("observation_start")
    observation_end = run_overrides.get("observation_end")
    if observation_start is not None or observation_end is not None:
        declared_start = canonical["date_scope"]["observation_start"]
        declared_end = canonical["date_scope"]["observation_end"]
        if declared_start is not None and observation_start is not None:
            if _parse_date(observation_start, "run_overrides.observation_start") != date.fromisoformat(declared_start):
                raise ResearchPlanError(
                    "run_overrides.observation_start contradicts the declared plan window; "
                    "a common condition change requires a new plan version"
                )
        if declared_end is not None and observation_end is not None:
            if _parse_date(observation_end, "run_overrides.observation_end") != date.fromisoformat(declared_end):
                raise ResearchPlanError(
                    "run_overrides.observation_end contradicts the declared plan window; "
                    "a common condition change requires a new plan version"
                )
        canonical["date_scope"]["observation_start"] = (
            declared_start if declared_start is not None
            else _parse_date(observation_start, "run_overrides.observation_start").isoformat()
        )
        canonical["date_scope"]["observation_end"] = (
            declared_end if declared_end is not None
            else _parse_date(observation_end, "run_overrides.observation_end").isoformat()
        )
    identity = dict(canonical.get("strategy_identity") or {})
    overrides_identity = run_overrides.get("strategy_identity")
    if overrides_identity:
        if not isinstance(overrides_identity, Mapping):
            raise ResearchPlanError("run_overrides.strategy_identity must be a JSON object")
        for key, value in overrides_identity.items():
            if key in identity and identity[key] != value:
                raise ResearchPlanError(
                    f"run_overrides.strategy_identity[{key!r}] contradicts the declared plan value"
                )
            identity[str(key)] = value
    canonical["strategy_identity"] = identity
    resolved = ResearchPlan.from_mapping(canonical)
    return resolved, (IDENTITY_COMPLETE if resolved.is_complete()
                      else IDENTITY_INCOMPLETE_MISSING_FIELDS)
