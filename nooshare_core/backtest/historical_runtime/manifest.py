"""Run Manifest and the five-field Input Evidence Fingerprint.

Two distinct run identities are recorded (Run Identity V2 dual-identity, per
p0-scratch-design §1.2 边界4 and matrix.md §4): the consumed StrategyRun and the
BacktestRun this Host produced. The manifest also freezes the five-field input
fingerprint ``(source_product, listing_id, date_range, row_count, content_hash)``
so a later reader can detect that the inputs changed.

B1: execution/research fingerprints and input_separation are bound to the
clocks' sealed provenance, not to the position of a fingerprint in a list.
The seal's ``(source_product, content_digest, trust_domain)`` are recorded so a
reader can verify which trusted issuer produced each market input.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum

from nooshare_core.backtest.historical_runtime.models import Position, StrategyRunRef
from nooshare_core.backtest.historical_runtime.provenance import ProvenanceSeal


class Replayability(str, Enum):
    FULL = "FULL"
    LIMITED = "LIMITED"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class InputEvidenceFingerprint:
    """Five-field input fingerprint (p0-scratch-design §2.3)."""

    source_product: str
    listing_id: str
    date_range: tuple[date, date]
    row_count: int
    content_hash: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source_product": self.source_product,
            "listing_id": self.listing_id,
            "date_range": [self.date_range[0].isoformat(), self.date_range[1].isoformat()],
            "row_count": self.row_count,
            "content_hash": self.content_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> InputEvidenceFingerprint:
        """Reconstruct a fingerprint from its serialized dict form."""
        date_range_raw = data["date_range"]
        if isinstance(date_range_raw, (list, tuple)):
            start = date.fromisoformat(date_range_raw[0])
            end = date.fromisoformat(date_range_raw[1])
        else:
            raise ValueError(f"Invalid date_range format: {date_range_raw!r}")
        return cls(
            source_product=str(data["source_product"]),
            listing_id=str(data["listing_id"]),
            date_range=(start, end),
            row_count=int(data["row_count"]),
            content_hash=str(data["content_hash"]),
        )

    def matches_content(self, actual_content_hash: str) -> bool:
        """Verify the fingerprint's content_hash matches actual data."""
        return self.content_hash == actual_content_hash


def _dec(value: Decimal | None) -> str | None:
    return None if value is None else str(Decimal(value))


def _seal_dict(seal: ProvenanceSeal | None) -> dict[str, object] | None:
    """Serializable projection of a seal's evidence fields."""
    if seal is None:
        return None
    return {
        "source_product": seal.source_product,
        "calendar_source": seal.calendar_source,
        "content_digest": seal.content_digest,
        "trust_domain": seal.trust_domain,
    }


@dataclass
class RunManifest:
    """Frozen result + evidence record for one BacktestRun (backtest.run_manifest)."""

    backtest_run_id: str
    strategy_run_ref: StrategyRunRef
    listing_id: str | None
    start_date: date
    end_date: date
    initial_cash: Decimal
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    input_fingerprints: list[InputEvidenceFingerprint] = field(default_factory=list)
    # B4 Run Input Evidence Bundle (``evidence_bundle.InputEvidenceBundle.to_dict``):
    # the exact inputs the run consumed, embedded. ``replayability`` is DERIVED
    # from it by the runner (FULL only when every required input is embedded and
    # verifies); the default stays LIMITED for manifests built without one.
    input_evidence_bundle: dict[str, object] | None = None
    replayability: Replayability = Replayability.LIMITED

    # B1: explicit, seal-bound fingerprint slots. These are set by the runner
    # from the actual clock objects; callers never infer them from list order.
    execution_fingerprint_ref: InputEvidenceFingerprint | None = None
    research_fingerprint_ref: InputEvidenceFingerprint | None = None
    execution_provenance: ProvenanceSeal | None = None
    research_provenance: ProvenanceSeal | None = None

    # P1 multi-security: a universe run has listing_id=None and these set.
    universe_tag: str | None = None
    universe_size: int = 0

    signal_count: int = 0
    order_count: int = 0
    fill_count: int = 0
    rejected_count: int = 0

    # Execution semantics disclosure (B1 (c)): a number is meaningless without
    # the semantics that produced it. ``execution_engine`` names the kernel and
    # its version; ``execution_semantics`` carries allocation, costs, rules,
    # lot and price-convention parameters; ``fill_policy`` is the kernel's own
    # fill assumption text.
    execution_engine: str | None = None
    execution_semantics: dict[str, object] | None = None
    fill_policy: str | None = None

    # Full event-chain counts (canonical kernel runs). Legacy minimal runs leave
    # these at 0 because they do not produce trades / equity curves.
    trade_count: int = 0
    exit_event_count: int = 0
    deviation_count: int = 0
    equity_point_count: int = 0
    ledger_entry_count: int = 0

    final_cash: Decimal | None = None
    final_positions: dict[str, Position] = field(default_factory=dict)
    final_equity: Decimal | None = None

    # G8: digest of the persisted event families, computed from the canonical
    # result at publication. It is intentionally separate from
    # result_content_hash (which covers the full in-memory result).
    db_fact_digest: str | None = None
    db_fact_digest_version: int | None = None

    def finish(
        self,
        *,
        final_cash: Decimal,
        final_positions: dict[str, Position],
        final_equity: Decimal,
        signal_count: int,
        order_count: int,
        fill_count: int,
        rejected_count: int,
        trade_count: int = 0,
        exit_event_count: int = 0,
        deviation_count: int = 0,
        equity_point_count: int = 0,
        ledger_entry_count: int = 0,
    ) -> None:
        self.finished_at = datetime.now(UTC)
        self.final_cash = Decimal(final_cash)
        self.final_positions = dict(final_positions)
        self.final_equity = Decimal(final_equity)
        self.signal_count = signal_count
        self.order_count = order_count
        self.fill_count = fill_count
        self.rejected_count = rejected_count
        self.trade_count = trade_count
        self.exit_event_count = exit_event_count
        self.deviation_count = deviation_count
        self.equity_point_count = equity_point_count
        self.ledger_entry_count = ledger_entry_count

    @property
    def execution_fingerprint(self) -> InputEvidenceFingerprint | None:
        """Raw execution/mark input, bound to the execution clock's seal."""
        return self.execution_fingerprint_ref

    @property
    def research_fingerprint(self) -> InputEvidenceFingerprint | None:
        """HFQ research input, bound to the research clock's seal."""
        return self.research_fingerprint_ref

    @property
    def input_separation(self) -> str:
        """B1: derived from the two seals, never from fingerprint list length.

        Two independently sealed inputs with different source products are
        dual-provenanced. A single seal, two identical seals, or a missing seal
        are all single_legacy.
        """
        execution_seal = self.execution_provenance
        research_seal = self.research_provenance
        if (
            execution_seal is not None
            and research_seal is not None
            and execution_seal.source_product != research_seal.source_product
        ):
            return "dual_provenanced"
        return "single_legacy"

    def to_dict(self) -> dict[str, object]:
        return {
            "backtest_run_id": self.backtest_run_id,
            "strategy_run_ref": {
                "strategy_run_id": self.strategy_run_ref.strategy_run_id,
                "schema_version": self.strategy_run_ref.schema_version,
                "content_hash": self.strategy_run_ref.content_hash,
                "plugin_artifact_hash": self.strategy_run_ref.plugin_artifact_hash,
                "strategy_repo_commit": self.strategy_run_ref.strategy_repo_commit,
                "contract_version": self.strategy_run_ref.contract_version,
                "plugin_id": self.strategy_run_ref.plugin_id,
                "plugin_version": self.strategy_run_ref.plugin_version,
            },
            "listing_id": self.listing_id,
            "universe_tag": self.universe_tag,
            "universe_size": self.universe_size,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "initial_cash": _dec(self.initial_cash),
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "input_fingerprints": [fp.to_dict() for fp in self.input_fingerprints],
            "input_provenance": {
                "execution": _seal_dict(self.execution_provenance),
                "research": _seal_dict(self.research_provenance),
            },
            "input_separation": self.input_separation,
            "input_evidence_bundle": self.input_evidence_bundle,
            "replayability": self.replayability.value,
            "signal_count": self.signal_count,
            "order_count": self.order_count,
            "fill_count": self.fill_count,
            "rejected_count": self.rejected_count,
            "trade_count": self.trade_count,
            "exit_event_count": self.exit_event_count,
            "deviation_count": self.deviation_count,
            "equity_point_count": self.equity_point_count,
            "ledger_entry_count": self.ledger_entry_count,
            "execution_engine": self.execution_engine,
            "execution_semantics": self.execution_semantics,
            "fill_policy": self.fill_policy,
            "final_cash": _dec(self.final_cash),
            "final_equity": _dec(self.final_equity),
            "db_fact_digest": self.db_fact_digest,
            "db_fact_digest_version": self.db_fact_digest_version,
            "final_positions": {
                lid: {
                    "quantity": p.quantity,
                    "average_cost": str(Decimal(p.average_cost)),
                    "realized_pnl": str(Decimal(p.realized_pnl)),
                }
                for lid, p in self.final_positions.items()
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False, sort_keys=True)


# Volatile wall-clock fields are excluded from the result digest: two runs over
# the same inputs must hash identically so a repeated publication of the same
# backtest_run_id is recognizable as a duplicate instead of a conflict.
_VOLATILE_MANIFEST_FIELDS = (
    "started_at",
    "finished_at",
    "db_fact_digest",
    "db_fact_digest_version",
)


_EVENT_LIST_KEYS = (
    "orders",
    "fills",
    "trades",
    "trade_fill_allocations",
    "exit_events",
    "ledger",
    "positions",
    "equity_curve",
    "deviations",
)


def _event_sort_key(value: object) -> tuple:
    """Stable ordering for event objects before hashing."""
    if not isinstance(value, dict):
        return (str(value),)
    return (
        value.get("trade_date") or value.get("date") or value.get("decision_date") or 0,
        value.get("order_id") or value.get("fill_id") or value.get("trade_id")
        or value.get("exit_event_id") or value.get("symbol") or value.get("check_id") or "",
        value.get("seq") if value.get("seq") is not None else -1,
    )


def result_content_hash(
    manifest: RunManifest,
    result: object | None = None,
    checks: object | None = None,
) -> str:
    """Deterministic SHA-256 over the complete execution result.

    With ``result`` the digest covers every persisted event family (orders,
    fills, trades, allocations, exits, ledger, positions, equity, deviations)
    and the validation outcomes, not just the manifest summary. Without it the
    legacy/minimal publication path keeps the manifest-only digest.

    Two publications with the same ``backtest_run_id`` are a duplicate only when
    this complete digest matches; an event-level change is a conflict even if
    the manifest summary is unchanged.
    """
    from dataclasses import asdict, is_dataclass

    manifest_dict = {
        key: value
        for key, value in manifest.to_dict().items()
        if key not in _VOLATILE_MANIFEST_FIELDS
    }
    # The Evidence Bundle's embedded input content is replay material, not an
    # output; the output digest binds it through each item's content digest so
    # two runs over different inputs never hash alike, without hashing megabytes
    # of bars on every publication.
    bundle = manifest_dict.get("input_evidence_bundle")
    if isinstance(bundle, dict):
        manifest_dict["input_evidence_bundle"] = {
            "schema_version": bundle.get("schema_version"),
            "replayability": bundle.get("replayability"),
            "items": [
                {"name": item.get("name"), "content_sha256": item.get("content_sha256")}
                for item in bundle.get("items", [])  # type: ignore[union-attr]
                if isinstance(item, dict)
            ],
        }
    payload: dict[str, object] = {"manifest": manifest_dict}
    if result is not None:
        result_dict = result.to_dict() if hasattr(result, "to_dict") else asdict(result)
        if isinstance(result_dict, dict):
            for key in _EVENT_LIST_KEYS:
                value = result_dict.get(key)
                if isinstance(value, list):
                    result_dict[key] = sorted(value, key=_event_sort_key)
        payload["result"] = result_dict
    if checks is not None:
        check_list = []
        for check in checks:  # type: ignore[union-attr]
            check_list.append(asdict(check) if is_dataclass(check) else check)
        check_list.sort(key=lambda item: str(item.get("check_id", "")))
        payload["checks"] = check_list

    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
