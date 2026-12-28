"""Thesis — the identity base for Strategy's signal-producing strategies.

A Thesis is a named, versioned piece of strategy research code. It implements
the Backtest-owned ``StrategyPlugin`` contract (``generate_signals``) and
declares nothing here but its identity: parameters, feature inputs and run state
belong to the concrete Thesis, and the mapping from ``PLUGIN_ID`` to
implementation lives in ``theses/catalog.py``.

Deliberately absent: a registry service, a database-backed catalogue, lifecycle
hooks, auto-discovery. The catalog is a static dict so ``strategy signal
generate --thesis <id>`` resolves deterministically and a typo fails at parse
time instead of halfway through a run.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from nooshare_core.backtest.historical_runtime.models import Signal
from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

if TYPE_CHECKING:
    from datetime import date

    from nooshare_core.backtest.historical_runtime.universe import Universe

    from nooshare_core.strategy.infrastructure.feature_reader import FeatureRequest
    from nooshare_core.strategy.theses.context import ThesisContext


def canonical_json(value: Any) -> str:
    """Stable JSON text: sorted keys, no whitespace, UTF-8 preserved."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def params_sha256(canonical: dict[str, Any]) -> str:
    """Digest of a parameter snapshot, independent of dict insertion order."""
    return hashlib.sha256(canonical_json(canonical).encode("utf-8")).hexdigest()


SCORE_SCALE = Decimal("0.00000001")
"""``strategy_lab.signal_dataset.score`` is NUMERIC(20,8) — this is its scale."""


def quantize_score(score: float | Decimal | None) -> float | None:
    """Round a research score to the scale the Signal Dataset column stores.

    The dataset content hash is computed twice: by Strategy over the in-memory
    signals, and by Backtest over the rows it reads back. A score carrying more
    precision than the column survives the first hash but not the round trip, so
    every score is quantized when the Signal is built. ``None`` stays ``None``.
    """
    if score is None:
        return None
    return float(Decimal(str(score)).quantize(SCORE_SCALE))


class ThesisParams(Protocol):
    """What a Thesis's parameter object owes the GenerateSignalRun Task.

    Implementations are frozen dataclasses that validate at construction time
    (fail closed) and can describe themselves as a JSON snapshot plus, when the
    thesis reads published features, the one feature input it needs.
    """

    schema_version: str

    def canonical(self) -> dict[str, Any]:
        """JSON-serialisable parameter snapshot recorded on the StrategyRun."""
        ...

    def feature_request(
        self, universe: Universe, start_date: date, end_date: date
    ) -> FeatureRequest | None:
        """The feature input this run needs, or None for a market-only thesis."""
        ...


def params_from_mapping(params_type: type[Any], raw: Mapping[str, Any]) -> Any:
    """Build a params dataclass from CLI ``--param key=JSON_VALUE`` pairs.

    Unknown keys are an error, not an ignored extra: a misspelled parameter must
    fail the run instead of silently running with a default the caller did not
    ask for. Type errors surface from the dataclass constructor.
    """
    allowed = {field.name for field in dataclass_fields(params_type)}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(
            f"unknown parameter(s) for {params_type.__name__}: "
            f"{', '.join(unknown)}; accepted: {', '.join(sorted(allowed))}"
        )
    return params_type(**raw)


@dataclass(frozen=True)
class DecisionBatch:
    """One decision day: the target set plus the ENTRY/EXIT events it produced.

    ``selections`` is the complete ranked target set for the day, including an
    empty tuple. ``signals`` contains only events (new entries and dropped
    names); a retained member has no event and is still represented in the
    selection snapshot. Legacy theses may return only signals.
    """

    selections: tuple[Selection, ...] = ()
    signals: tuple[Signal, ...] = ()


class Thesis:
    """Base class for Strategy theses.

    Subclasses MUST declare ``NAME``, ``PLUGIN_ID`` and ``PLUGIN_VERSION`` as
    class variables and implement ``generate_signals``. ``PLUGIN_ID`` is the key
    of the static catalog and the ``plugin_id`` recorded on every StrategyRun,
    so it is stable for the life of the algorithm; ``PLUGIN_VERSION`` changes
    when the algorithm or its parameter semantics change.

    A stateful subclass that supports historical continuation exposes
    ``restore_state(state)`` and, if its rules count trading days since a
    restored date (e.g. a cooldown), ``calendar_coverage_start() -> date | None``
    so the Host's official trading calendar covers that earliest date across a
    run split. The GenerateSignalRun Task forwards the declared date to the
    Historical Runtime as ``calendar_start``.
    """

    NAME: ClassVar[str]
    PLUGIN_ID: ClassVar[str]
    PLUGIN_VERSION: ClassVar[str]

    def __init__(self, strategy_run_id: str) -> None:
        if not strategy_run_id or not str(strategy_run_id).strip():
            raise ValueError("strategy_run_id is required")
        self.strategy_run_id = strategy_run_id

    def plugin_id(self) -> str:
        return self.PLUGIN_ID

    def plugin_version(self) -> str:
        return self.PLUGIN_VERSION

    def generate_signals(self, context: ThesisContext) -> Sequence[Signal]:
        """Produce the signals decided at ``context.as_of_date``.

        Typed against Strategy's ``ThesisContext``, which satisfies Backtest's
        ``DecisionContext`` structurally (same market accessors, plus the
        decision-day feature slice), so the same instance is callable through
        the Plugin Contract. Every returned Signal must carry this run's
        ``strategy_run_id`` and be dated at the decision day.
        """
        raise NotImplementedError
