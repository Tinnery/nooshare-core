"""Static Thesis catalog — the only place a PLUGIN_ID resolves to an implementation.

A literal table: no directory scanning, no entry points, no database registry,
no lifecycle framework. ``strategy signal generate --thesis <id>`` resolves
through ``resolve()``; an unknown id fails there, before any run state exists.

Each spec also carries the two facts the GenerateSignalRun Task needs before it
can plan a run:

  * ``input_mode`` — whether the thesis reads published features (and so needs a
    Feature Reader and a feature input fingerprint) or only market context;
  * ``produces_exits`` — an ENTRY-only thesis publishes a dataset that cannot
    close a position, so such a run must carry an explicit exit policy.

Identity is taken from the Thesis class constants, so the catalog cannot drift
from the implementation it points at; ``ThesisSpec.create`` re-checks anyway,
because a StrategyRun published under the wrong plugin_id is worse than a crash.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from typing import Any, Literal

from nooshare_core.strategy.theses.change_point_onset.params import ChangePointOnsetParams
from nooshare_core.strategy.theses.change_point_onset.plugin import ChangePointOnsetThesis
from nooshare_core.strategy.theses.first_volume.params import FirstVolumeParams
from nooshare_core.strategy.theses.first_volume.plugin import FirstVolumeThesis
from nooshare_core.strategy.theses.sma.params import SmaCrossParams
from nooshare_core.strategy.theses.sma.plugin import SmaCrossThesis
from nooshare_core.strategy.theses.thesis import Thesis
from nooshare_core.strategy.theses.zscore.params import ZScoreParams
from nooshare_core.strategy.theses.zscore.plugin import ZScoreThesis
from nooshare_core.strategy.theses.zscore_topn.params import ZScoreTopNParams
from nooshare_core.strategy.theses.zscore_topn.thesis import ZScoreTopNThesis
from nooshare_core.strategy.theses.zscore_activity_price.params import ZScoreActivityPriceParams
from nooshare_core.strategy.theses.zscore_activity_price.plugin import ZScoreActivityPriceThesis

InputMode = Literal["market", "feature"]


@dataclass(frozen=True)
class ThesisSpec:
    """One catalog entry: what a thesis is, what it needs, how to build it."""

    plugin_id: str
    name: str
    plugin_version: str
    input_mode: InputMode
    produces_exits: bool
    params_type: type[Any]
    factory: Callable[[str, Any], Thesis]

    def create(self, strategy_run_id: str, params: Any) -> Thesis:
        """Instantiate the thesis, verifying the spec against the implementation."""
        if not isinstance(params, self.params_type):
            raise TypeError(
                f"thesis {self.plugin_id!r} expects {self.params_type.__name__}, "
                f"got {type(params).__name__}"
            )
        thesis = self.factory(strategy_run_id, params)
        if thesis.plugin_id() != self.plugin_id:
            raise ValueError(
                f"catalog says {self.plugin_id!r} but the implementation reports "
                f"{thesis.plugin_id()!r}"
            )
        if thesis.plugin_version() != self.plugin_version:
            raise ValueError(
                f"catalog says version {self.plugin_version!r} but the "
                f"implementation reports {thesis.plugin_version()!r}"
            )
        return thesis

    def describe(self) -> dict[str, Any]:
        """Stable, JSON-serialisable description for CLI output and dry runs."""
        return {
            "plugin_id": self.plugin_id,
            "name": self.name,
            "plugin_version": self.plugin_version,
            "input_mode": self.input_mode,
            "produces_exits": self.produces_exits,
            "param_schema_version": params_schema_version(self.params_type),
            "params": sorted(
                field.name for field in dataclass_fields(self.params_type)
            ),
        }


def params_schema_version(params_type: type[Any]) -> str:
    """The parameter schema version a params dataclass declares."""
    version = getattr(params_type, "schema_version", None)
    if not isinstance(version, str) or not version:
        raise ValueError(
            f"{params_type.__name__} must declare a non-empty schema_version"
        )
    return version


_SPECS: tuple[ThesisSpec, ...] = (
    ThesisSpec(
        plugin_id=SmaCrossThesis.PLUGIN_ID,
        name=SmaCrossThesis.NAME,
        plugin_version=SmaCrossThesis.PLUGIN_VERSION,
        input_mode="market",
        produces_exits=True,
        params_type=SmaCrossParams,
        factory=SmaCrossThesis,
    ),
    ThesisSpec(
        plugin_id=ZScoreThesis.PLUGIN_ID,
        name=ZScoreThesis.NAME,
        plugin_version=ZScoreThesis.PLUGIN_VERSION,
        input_mode="feature",
        produces_exits=False,
        params_type=ZScoreParams,
        factory=ZScoreThesis,
    ),
    ThesisSpec(
        plugin_id=ZScoreTopNThesis.PLUGIN_ID,
        name=ZScoreTopNThesis.NAME,
        plugin_version=ZScoreTopNThesis.PLUGIN_VERSION,
        input_mode="feature",
        produces_exits=True,
        params_type=ZScoreTopNParams,
        factory=ZScoreTopNThesis,
    ),
    ThesisSpec(
        plugin_id=ChangePointOnsetThesis.PLUGIN_ID,
        name=ChangePointOnsetThesis.NAME,
        plugin_version=ChangePointOnsetThesis.PLUGIN_VERSION,
        input_mode="feature",
        produces_exits=False,
        params_type=ChangePointOnsetParams,
        factory=ChangePointOnsetThesis,
    ),
    ThesisSpec(
        plugin_id=ZScoreActivityPriceThesis.PLUGIN_ID,
        name=ZScoreActivityPriceThesis.NAME,
        plugin_version=ZScoreActivityPriceThesis.PLUGIN_VERSION,
        input_mode="feature",
        produces_exits=False,
        params_type=ZScoreActivityPriceParams,
        factory=ZScoreActivityPriceThesis,
    ),
    ThesisSpec(
        plugin_id=FirstVolumeThesis.PLUGIN_ID,
        name=FirstVolumeThesis.NAME,
        plugin_version=FirstVolumeThesis.PLUGIN_VERSION,
        input_mode="market",
        produces_exits=False,
        params_type=FirstVolumeParams,
        factory=FirstVolumeThesis,
    ),
)


def _build_catalog(specs: tuple[ThesisSpec, ...]) -> dict[str, ThesisSpec]:
    catalog: dict[str, ThesisSpec] = {}
    for spec in specs:
        if spec.plugin_id in catalog:
            raise RuntimeError(
                f"duplicate PLUGIN_ID in the thesis catalog: {spec.plugin_id!r}"
            )
        catalog[spec.plugin_id] = spec
    return catalog


CATALOG: dict[str, ThesisSpec] = _build_catalog(_SPECS)


def thesis_ids() -> tuple[str, ...]:
    """Catalog keys in declaration order (deterministic, not sorted)."""
    return tuple(spec.plugin_id for spec in _SPECS)


def resolve(plugin_id: str) -> ThesisSpec:
    """Look a thesis up by PLUGIN_ID, or fail with the list of valid ids."""
    try:
        return CATALOG[plugin_id]
    except KeyError:
        raise ValueError(
            f"unknown thesis {plugin_id!r}; available: {', '.join(thesis_ids())}"
        ) from None


def describe() -> tuple[dict[str, Any], ...]:
    """Every catalog entry, in declaration order."""
    return tuple(spec.describe() for spec in _SPECS)


__all__ = [
    "CATALOG",
    "InputMode",
    "ThesisSpec",
    "describe",
    "params_schema_version",
    "resolve",
    "thesis_ids",
]
