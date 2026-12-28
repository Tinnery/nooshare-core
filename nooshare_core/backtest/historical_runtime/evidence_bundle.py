"""Run Input Evidence Bundle — freeze what a BacktestRun actually consumed.

Design authority (backtest-implementation.md §3.1 / §7.3, construction plan
B4): a Run must be able to *recover* the exact inputs it consumed — the Signal
Dataset rows, the pinned Plugin Artifact, the HFQ research bars, the Raw
execution bars, the calendar, the listing / limit / suspension / corporate-
action facts and the execution configuration. Saving only a hash, a table
name or a natural key is not replay evidence.

This module implements that as a set of ``EvidenceItem`` values, each holding
its own canonical content **embedded** in the manifest:

    name, source_ref, schema_version, row_count, date_range,
    content_sha256, encoding, content (canonical JSON, optionally gzipped)

``verify`` re-hashes every item's content; ``decode`` returns the canonical
rows so a reader can rebuild the inputs without touching the current market
data. ``replayability`` is *derived* from the items, never asserted:

    FULL         every required input is embedded and verifies — the Signal
                 Dataset, both bar clocks, the calendar, the four fact sets
                 (identities, limit rules, suspension, corporate actions), the
                 execution config and the StrategyRun reference; and, for a
                 run a plugin drove, the Plugin Artifact bytes and the exact
                 StrategyRun parameters its factory was built with;
    LIMITED      some inputs are embedded (hash-only references count as
                 "present but not recoverable" and keep the run LIMITED);
    UNAVAILABLE  nothing is recoverable.

An item that carries only a digest (``content=None``) is still recorded — the
digest is useful for detecting change — but it is not replay evidence and the
run stays LIMITED. That is the honest version of "hash alone is not FULL".
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any

from nooshare_core.backtest.historical_runtime.manifest import Replayability

BUNDLE_SCHEMA_VERSION = "run-input-evidence/1"
CANONICALIZATION_VERSION = "canonical-json/1"

ENCODING_JSON = "json"
ENCODING_JSON_GZIP_BASE64 = "json+gzip+base64"
# Above this many UTF-8 bytes of canonical JSON an item is stored gzipped.
_GZIP_THRESHOLD_BYTES = 64 * 1024


class EvidenceItemName(str, Enum):
    """The inputs a canonical-kernel run consumes. The bundle vocabulary."""

    SIGNAL_DATASET = "signal_dataset"
    PLUGIN_ARTIFACT = "plugin_artifact"
    PLUGIN_INTENTS = "plugin_intents"
    RESEARCH_BARS = "research_bars_hfq"
    EXECUTION_BARS = "execution_bars_raw"
    CALENDAR = "trading_calendar"
    LISTING_IDENTITIES = "listing_identities"
    LIMIT_RULES = "limit_rules"
    SUSPENSION_FACTS = "trading_status"
    CORPORATE_ACTIONS = "corporate_actions"
    EXECUTION_CONFIG = "execution_config"
    STRATEGY_RUN_REF = "strategy_run_ref"
    STRATEGY_RUN_PARAMS = "strategy_run_params"


# Inputs whose absence or non-recoverability makes FULL replay impossible.
# Every fact set the kernel resolves against is required: a run that cannot
# show the identities / limit rules / suspension status / corporate actions it
# consumed is not replayable, however many other items it embedded.
# PLUGIN_ARTIFACT and STRATEGY_RUN_PARAMS are required only for runs a plugin
# drove (the bundle records that with ``plugin_driven``); a signal-only run
# never consumed them and does not require them.
REQUIRED_FOR_FULL: tuple[EvidenceItemName, ...] = (
    EvidenceItemName.SIGNAL_DATASET,
    EvidenceItemName.RESEARCH_BARS,
    EvidenceItemName.EXECUTION_BARS,
    EvidenceItemName.CALENDAR,
    EvidenceItemName.LISTING_IDENTITIES,
    EvidenceItemName.LIMIT_RULES,
    EvidenceItemName.SUSPENSION_FACTS,
    EvidenceItemName.CORPORATE_ACTIONS,
    EvidenceItemName.EXECUTION_CONFIG,
    EvidenceItemName.STRATEGY_RUN_REF,
)
REQUIRED_FOR_FULL_PLUGIN_DRIVEN: tuple[EvidenceItemName, ...] = (
    EvidenceItemName.PLUGIN_ARTIFACT,
    EvidenceItemName.STRATEGY_RUN_PARAMS,
)


def canonicalize(value: Any) -> Any:
    """Normalize a Python value into the canonical JSON shape.

    Decimal -> str (exact), date/datetime -> ISO, Enum -> value, bytes ->
    ``{"$bytes_hex": ...}``, dataclass -> dict of canonicalized fields, mapping
    -> dict with str keys, sequence -> list. Nothing is rounded or reformatted
    on the way through: a decoded value compares equal to the original.
    """
    import dataclasses
    from decimal import Decimal

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date,)):
        return value.isoformat()
    if isinstance(value, Enum):
        return canonicalize(value.value)
    if isinstance(value, bytes):
        return {"$bytes_hex": value.hex()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: canonicalize(getattr(value, f.name))
            for f in dataclasses.fields(value)
        }
    if isinstance(value, dict):
        return {str(k): canonicalize(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((canonicalize(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, (list, tuple)):
        return [canonicalize(v) for v in value]
    if hasattr(value, "to_dict"):
        return canonicalize(value.to_dict())
    return str(value)


def canonical_json(value: Any) -> str:
    """Deterministic JSON text: sorted keys, no incidental whitespace."""
    return json.dumps(
        canonicalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    )


def _encode(text: str) -> tuple[str, str]:
    raw = text.encode("utf-8")
    if len(raw) > _GZIP_THRESHOLD_BYTES:
        packed = base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii")
        return ENCODING_JSON_GZIP_BASE64, packed
    return ENCODING_JSON, text


def _decode(encoding: str, content: str) -> str:
    if encoding == ENCODING_JSON:
        return content
    if encoding == ENCODING_JSON_GZIP_BASE64:
        return gzip.decompress(base64.b64decode(content)).decode("utf-8")
    raise ValueError(f"unknown evidence encoding {encoding!r}")


def content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvidenceItem:
    """One frozen input: identity metadata plus its embedded canonical content."""

    name: str
    source_ref: str
    schema_version: str
    row_count: int
    date_range: tuple[date, date] | None
    content_sha256: str
    encoding: str
    # ``None`` = reference-only (digest known, content not frozen).
    content: str | None
    canonicalization: str = CANONICALIZATION_VERSION

    # -- construction ---------------------------------------------------------

    @classmethod
    def embed(
        cls,
        name: EvidenceItemName | str,
        *,
        source_ref: str,
        schema_version: str,
        rows: list[Any],
        date_range: tuple[date, date] | None = None,
    ) -> EvidenceItem:
        """Freeze ``rows`` as canonical JSON and hash the exact bytes stored."""
        text = canonical_json(rows)
        encoding, content = _encode(text)
        return cls(
            name=name.value if isinstance(name, EvidenceItemName) else str(name),
            source_ref=source_ref,
            schema_version=schema_version,
            row_count=len(rows),
            date_range=date_range,
            content_sha256=content_digest(text),
            encoding=encoding,
            content=content,
        )

    @classmethod
    def reference_only(
        cls,
        name: EvidenceItemName | str,
        *,
        source_ref: str,
        schema_version: str,
        content_sha256: str,
        row_count: int = 0,
        date_range: tuple[date, date] | None = None,
    ) -> EvidenceItem:
        """An input whose digest is known but whose content was not frozen.

        Useful for change detection; never sufficient for replay.
        """
        return cls(
            name=name.value if isinstance(name, EvidenceItemName) else str(name),
            source_ref=source_ref,
            schema_version=schema_version,
            row_count=row_count,
            date_range=date_range,
            content_sha256=content_sha256,
            encoding=ENCODING_JSON,
            content=None,
        )

    # -- reading --------------------------------------------------------------

    @property
    def recoverable(self) -> bool:
        """True iff the content is embedded AND its bytes match the digest."""
        return self.content is not None and self.verify()

    def canonical_text(self) -> str:
        if self.content is None:
            raise ValueError(f"evidence item {self.name!r} is a reference-only entry")
        return _decode(self.encoding, self.content)

    def decode(self) -> list[Any]:
        """The canonical rows as stored (no re-interpretation)."""
        return json.loads(self.canonical_text())

    def verify(self) -> bool:
        """Re-hash the embedded content and compare with ``content_sha256``."""
        if self.content is None:
            return False
        try:
            return content_digest(self.canonical_text()) == self.content_sha256
        except (ValueError, OSError):  # unknown encoding / corrupt gzip
            return False

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "source_ref": self.source_ref,
            "schema_version": self.schema_version,
            "row_count": self.row_count,
            "date_range": (
                None
                if self.date_range is None
                else [self.date_range[0].isoformat(), self.date_range[1].isoformat()]
            ),
            "content_sha256": self.content_sha256,
            "encoding": self.encoding,
            "canonicalization": self.canonicalization,
            "content": self.content,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceItem:
        raw_range = data.get("date_range")
        date_range = (
            None
            if raw_range is None
            else (date.fromisoformat(str(raw_range[0])), date.fromisoformat(str(raw_range[1])))
        )
        return cls(
            name=str(data["name"]),
            source_ref=str(data["source_ref"]),
            schema_version=str(data["schema_version"]),
            row_count=int(data["row_count"]),
            date_range=date_range,
            content_sha256=str(data["content_sha256"]),
            encoding=str(data["encoding"]),
            canonicalization=str(data.get("canonicalization", CANONICALIZATION_VERSION)),
            content=None if data.get("content") is None else str(data["content"]),
        )


@dataclass(frozen=True)
class InputEvidenceBundle:
    """All inputs one BacktestRun consumed, frozen at publication time.

    ``plugin_driven`` records whether the run called a plugin's
    ``manage_positions``. It is set by the runner from what actually executed,
    never inferred from which items happen to be present: a plugin-driven run
    whose artifact item was stripped still requires it and stays LIMITED.
    """

    items: tuple[EvidenceItem, ...] = field(default_factory=tuple)
    schema_version: str = BUNDLE_SCHEMA_VERSION
    plugin_driven: bool = False

    # -- construction ---------------------------------------------------------

    def with_item(self, item: EvidenceItem) -> InputEvidenceBundle:
        """Replace (or add) an item by name; the bundle stays immutable."""
        kept = tuple(existing for existing in self.items if existing.name != item.name)
        return InputEvidenceBundle(
            items=kept + (item,),
            schema_version=self.schema_version,
            plugin_driven=self.plugin_driven,
        )

    def item(self, name: EvidenceItemName | str) -> EvidenceItem | None:
        key = name.value if isinstance(name, EvidenceItemName) else str(name)
        for existing in self.items:
            if existing.name == key:
                return existing
        return None

    # -- verification and replay level ----------------------------------------

    def verify(self) -> dict[str, bool]:
        """Per-item content verification (reference-only items verify False)."""
        return {existing.name: existing.verify() for existing in self.items}

    def required_names(self) -> tuple[EvidenceItemName, ...]:
        """Required inputs for this run; a plugin-driven run adds its two."""
        required = list(REQUIRED_FOR_FULL)
        if self.plugin_driven:
            required.extend(REQUIRED_FOR_FULL_PLUGIN_DRIVEN)
        return tuple(required)

    def replayability(self) -> Replayability:
        """Derived replay level — see the module docstring. Never asserted."""
        recoverable = {
            existing.name for existing in self.items if existing.recoverable
        }
        if not recoverable:
            return Replayability.UNAVAILABLE
        missing = [
            required.value
            for required in self.required_names()
            if required.value not in recoverable
        ]
        return Replayability.LIMITED if missing else Replayability.FULL

    def limitations(self) -> list[str]:
        """Why the run is not FULL — the names of inputs not recoverable."""
        if self.replayability() == Replayability.FULL:
            return []
        recoverable = {existing.name for existing in self.items if existing.recoverable}
        missing = [
            required.value
            for required in self.required_names()
            if required.value not in recoverable
        ]
        return [
            f"{name}: " + ("not recoverable" if self.item(name) is not None else "absent")
            for name in missing
        ]

    # -- recovery -------------------------------------------------------------

    def recover(self, name: EvidenceItemName | str) -> list[Any]:
        """Return the frozen rows of one input, verifying them first.

        Raises ``ValueError`` when the item is absent, reference-only, or its
        content no longer matches its digest: a reader must never rebuild a run
        from inputs that fail verification.
        """
        item = self.item(name)
        if item is None:
            raise ValueError(f"evidence item {name!r} is not in the bundle")
        if not item.recoverable:
            raise ValueError(
                f"evidence item {name!r} is not recoverable "
                "(reference-only or content digest mismatch)"
            )
        return item.decode()

    # -- recovery -------------------------------------------------------------

    def recover_strategy_run_params(self) -> dict[str, Any]:
        """The StrategyRun parameters the plugin factory was built with.

        The ``strategy_run_params`` item is verified before decoding; the
        decoded row must carry a JSON object under ``params`` and its recorded
        ``params_sha256`` must match the canonical form of that object, so a
        row edited after the fact is refused even if the item digest was
        recomputed to match the edit.
        """
        rows = self.recover(EvidenceItemName.STRATEGY_RUN_PARAMS)
        if len(rows) != 1:
            raise ValueError(
                f"strategy_run_params evidence must hold exactly one row, found {len(rows)}"
            )
        params = rows[0].get("params")
        if not isinstance(params, dict):
            raise ValueError("strategy_run_params evidence row has no params object")
        recorded = str(rows[0].get("params_sha256", ""))
        if recorded != content_digest(canonical_json(params)):
            raise ValueError(
                "strategy_run_params content does not match its recorded params_sha256"
            )
        return params

    # -- serialization --------------------------------------------------------

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "plugin_driven": self.plugin_driven,
            "replayability": self.replayability().value,
            "limitations": self.limitations(),
            "items": [existing.to_dict() for existing in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InputEvidenceBundle:
        items = tuple(
            EvidenceItem.from_dict(entry) for entry in data.get("items", [])
        )
        version = str(data.get("schema_version", BUNDLE_SCHEMA_VERSION))
        # Bundles written before the flag existed: fall back to whether an
        # artifact item was recorded, which is the best evidence they carry.
        plugin_driven = bool(data.get("plugin_driven")) or any(
            existing.name == EvidenceItemName.PLUGIN_ARTIFACT.value for existing in items
        )
        return cls(items=items, schema_version=version, plugin_driven=plugin_driven)


FACT_STATUS_LOADED = "loaded"
FACT_STATUS_EMPTY = "empty"
FACT_STATUS_NOT_PROVIDED = "not_provided"


def _fact_rows(facts: Any, *, fact_set: str) -> list[Any]:
    """Flatten a loaded fact container into explicit canonical rows.

    The first row is always a status row for the whole set, so a reader can
    tell the three cases apart instead of inferring them from an empty list:

    ``{"fact_set", "status": "not_provided", "row_count": 0}``
        no fact source was configured for this run — the kernel resolved
        nothing because it was given nothing; this is NOT "the database had
        no such facts";
    ``{"fact_set", "status": "empty", "row_count": 0}``
        a source was loaded and returned zero facts — an explicit empty fact
        set, which is itself a consumed input worth freezing;
    ``{"fact_set", "status": "loaded", "row_count": N}`` followed by N rows
        the facts themselves: a Mapping keyed by listing yields
        ``{"listing_id", "fact"}`` rows; a dataclass resolver yields one row
        per field (``{"field", "listing_id", "fact"}`` per listing for
        mapping-valued fields, otherwise ``{"field", "fact"}``); a sequence
        yields one row per element.
    """
    import dataclasses

    def status(kind: str, count: int) -> dict[str, Any]:
        return {"fact_set": fact_set, "status": kind, "row_count": count}

    if facts is None:
        return [status(FACT_STATUS_NOT_PROVIDED, 0)]
    if isinstance(facts, Mapping):
        if not facts:
            return [status(FACT_STATUS_EMPTY, 0)]
        return [status(FACT_STATUS_LOADED, len(facts))] + [
            {"listing_id": key, "fact": canonicalize(value)}
            for key, value in sorted(facts.items())
        ]
    if dataclasses.is_dataclass(facts) and not isinstance(facts, type):
        rows: list[Any] = []
        for f in dataclasses.fields(facts):
            value = getattr(facts, f.name)
            if isinstance(value, Mapping):
                # One row per listing; an empty mapping still gets a row so the
                # field's emptiness is recorded, not implied by its absence.
                if not value:
                    rows.append({"field": f.name, "fact": {}})
                    continue
                rows.extend(
                    {"field": f.name, "listing_id": key, "fact": canonicalize(item)}
                    for key, item in sorted(value.items())
                )
            else:
                rows.append({"field": f.name, "fact": canonicalize(value)})
        return [status(FACT_STATUS_LOADED, len(rows))] + rows
    if isinstance(facts, (list, tuple)):
        if not facts:
            return [status(FACT_STATUS_EMPTY, 0)]
        return [status(FACT_STATUS_LOADED, len(facts))] + [canonicalize(item) for item in facts]
    return [status(FACT_STATUS_LOADED, 1), canonicalize(facts)]


def build_run_evidence_bundle(
    *,
    strategy_run_ref: Any,
    dataset: Any,
    research_clock: Any,
    execution_clock: Any,
    days: list[date],
    execution_bars_by_date: dict[int, dict[str, Any]],
    execution_semantics: dict[str, object] | None,
    execution_engine: str | None,
    start_date: date,
    end_date: date,
    universe_listings: list[str],
    identity_facts: Any,
    limit_facts: Any,
    suspension_facts: Any,
    corporate_actions: Any,
    intent_log: list[Any] | None = None,
    plugin_identity: dict[str, object] | None = None,
    strategy_run_params: Mapping[str, object] | None = None,
) -> InputEvidenceBundle:
    """Freeze every input the canonical kernel consumed for one run.

    Bars are frozen from the exact objects the run used: research bars from the
    sealed research clock's store (what the Plugin context exposes) and
    execution bars from ``build_kernel_bars`` output (what the kernel priced,
    including resolved limit prices and suspension flags).

    The fact arguments are the loaded resolver objects (or static mappings)
    the run resolved against; ``_fact_rows`` flattens them into explicit
    status + fact rows, so what is frozen is the loaded fact set, not a
    re-query, and an empty set is never confused with a missing one.

    ``plugin_identity`` marks the run as plugin-driven: the bundle then
    requires the artifact bytes (attached by the Task) and the
    ``strategy_run_params`` the factory was built with.
    """
    date_range = (start_date, end_date)
    research_seal = research_clock.seal
    execution_seal = execution_clock.seal
    plugin_driven = plugin_identity is not None

    signal_rows = [canonicalize(s) for s in dataset.signals] if hasattr(dataset, "signals") else []
    for selection in getattr(dataset, "selections", ()) or ():
        signal_rows.append({"selection": canonicalize(selection)})
    decision_days = list(getattr(dataset, "decision_days", ()) or ())
    items: list[EvidenceItem] = [
        EvidenceItem.embed(
            EvidenceItemName.SIGNAL_DATASET,
            source_ref=(
                "strategy_lab.signal_dataset"
                f"[strategy_run_id={strategy_run_ref.strategy_run_id}]"
            ),
            schema_version=str(strategy_run_ref.schema_version),
            rows=signal_rows
            + ([{"decision_days": canonicalize(decision_days)}] if decision_days else []),
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.STRATEGY_RUN_REF,
            source_ref=(
                "strategy_lab.strategy_run"
                f"[strategy_run_id={strategy_run_ref.strategy_run_id}]"
            ),
            schema_version=str(strategy_run_ref.schema_version),
            rows=[canonicalize(strategy_run_ref)],
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.RESEARCH_BARS,
            source_ref=(
                f"{research_seal.source_product}/{research_seal.calendar_source} "
                f"(trust_domain={research_seal.trust_domain}, "
                f"digest={research_seal.content_digest})"
                if research_seal is not None
                else str(research_clock.source_product)
            ),
            schema_version=str(research_clock.source_product or "unknown"),
            rows=[canonicalize(bar) for bar in research_clock.bar_store.all_bars()],
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.EXECUTION_BARS,
            source_ref=(
                f"{execution_seal.source_product}/{execution_seal.calendar_source} "
                f"(trust_domain={execution_seal.trust_domain}, "
                f"digest={execution_seal.content_digest})"
                if execution_seal is not None
                else str(execution_clock.source_product)
            ),
            schema_version=str(execution_clock.source_product or "unknown"),
            rows=[
                canonicalize(bar)
                for day_key in sorted(execution_bars_by_date)
                for _, bar in sorted(execution_bars_by_date[day_key].items())
            ],
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.CALENDAR,
            source_ref=str(research_clock.calendar_source),
            schema_version=str(research_clock.calendar_source),
            rows=[{"trade_date": day.isoformat()} for day in days],
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.LISTING_IDENTITIES,
            source_ref="market.listing (point-in-time identity resolver)",
            schema_version=CANONICALIZATION_VERSION,
            rows=_fact_rows(identity_facts, fact_set="listing_identities"),
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.LIMIT_RULES,
            source_ref="market.listing_price_limit (point-in-time resolver)",
            schema_version=CANONICALIZATION_VERSION,
            rows=_fact_rows(limit_facts, fact_set="limit_rules"),
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.SUSPENSION_FACTS,
            source_ref="market.trading_status (point-in-time resolver)",
            schema_version=CANONICALIZATION_VERSION,
            rows=_fact_rows(suspension_facts, fact_set="trading_status"),
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.CORPORATE_ACTIONS,
            source_ref="market.corporate_action (point-in-time loader)",
            schema_version=CANONICALIZATION_VERSION,
            rows=_fact_rows(corporate_actions, fact_set="corporate_actions"),
            date_range=date_range,
        ),
        EvidenceItem.embed(
            EvidenceItemName.EXECUTION_CONFIG,
            source_ref="backtest.host.execution_config",
            schema_version=str(execution_engine or "unknown"),
            rows=[
                {
                    "execution_engine": execution_engine,
                    "execution_semantics": canonicalize(execution_semantics or {}),
                    "universe": sorted(universe_listings),
                    "date_range": [start_date.isoformat(), end_date.isoformat()],
                }
            ],
            date_range=date_range,
        ),
    ]
    if plugin_driven:
        assert plugin_identity is not None
        # The artifact bytes are attached by the Task that loaded the plugin
        # (``with_item``); until then the run records the pinned digest only
        # and stays LIMITED, which is exactly what a hash alone deserves.
        items.append(
            EvidenceItem.reference_only(
                EvidenceItemName.PLUGIN_ARTIFACT,
                source_ref=str(plugin_identity.get("artifact_filename", "pinned plugin artifact")),
                schema_version=str(plugin_identity.get("contract_version", "unknown")),
                content_sha256=str(plugin_identity.get("plugin_artifact_hash", "")),
            )
        )
        # The exact parameters the plugin factory was built with. Without them
        # the plugin cannot be rebuilt identically, so a missing mapping is a
        # reference-only item (recorded, not recoverable) and the run is LIMITED.
        if strategy_run_params is None:
            items.append(
                EvidenceItem.reference_only(
                    EvidenceItemName.STRATEGY_RUN_PARAMS,
                    source_ref=(
                        "strategy_lab.strategy_run.params"
                        f"[strategy_run_id={strategy_run_ref.strategy_run_id}]"
                    ),
                    schema_version=CANONICALIZATION_VERSION,
                    content_sha256="",
                )
            )
        else:
            items.append(
                EvidenceItem.embed(
                    EvidenceItemName.STRATEGY_RUN_PARAMS,
                    source_ref=(
                        "strategy_lab.strategy_run.params"
                        f"[strategy_run_id={strategy_run_ref.strategy_run_id}]"
                    ),
                    schema_version=CANONICALIZATION_VERSION,
                    rows=[
                        {
                            "params": canonicalize(dict(strategy_run_params)),
                            "params_sha256": content_digest(
                                canonical_json(canonicalize(dict(strategy_run_params)))
                            ),
                        }
                    ],
                    date_range=date_range,
                )
            )
    if intent_log:
        items.append(
            EvidenceItem.embed(
                EvidenceItemName.PLUGIN_INTENTS,
                source_ref="manage_positions() TradeIntents resolved by the Host",
                schema_version=CANONICALIZATION_VERSION,
                rows=[canonicalize(record) for record in intent_log],
                date_range=date_range,
            )
        )
    return InputEvidenceBundle(items=tuple(items), plugin_driven=plugin_driven)


__all__ = [
    "BUNDLE_SCHEMA_VERSION",
    "CANONICALIZATION_VERSION",
    "FACT_STATUS_EMPTY",
    "FACT_STATUS_LOADED",
    "FACT_STATUS_NOT_PROVIDED",
    "EvidenceItem",
    "EvidenceItemName",
    "InputEvidenceBundle",
    "REQUIRED_FOR_FULL",
    "REQUIRED_FOR_FULL_PLUGIN_DRIVEN",
    "Replayability",
    "build_run_evidence_bundle",
    "canonical_json",
    "canonicalize",
    "content_digest",
]
