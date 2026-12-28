"""ZScore Top-N entry -> Activity onset -> Price confirmation stage study.

Design ``change-point-onset-experiment.md`` §10 (accepted 2026-12-24). One
deterministic per-listing event state machine serves the five arms Z / ZA /
ZP / ZAP / AP; an arm only changes which stage conditions are required.

Discipline encoded here (§10.2 / §10.3):

* A ZCandidate is produced only when Top-N membership goes from a known
  ``False`` to ``True``. A previous day whose membership cannot be judged
  (no bar, missing feature, unknown Universe state) is ``UNKNOWN`` and never
  manufactures an entry event.
* Both CUSUM detectors are updated continuously for every tradable Universe
  member; the ZScore gate never pauses, resets or skips detector state.
* Stage windows are counted on the official trading calendar. A day without
  a bar is not a detector update (no zero, no fill) but the window advances.
* Pairing is one-to-one: one ZCandidate accepts the earliest in-window
  Activity crossing as onset; one onset accepts the earliest later positive
  Price crossing. Same-day crossings are counted as ``same_day`` diagnostics
  and never enter the main flow.
* Every listing has at most one open chain; a 40-trading-day refractory
  period after the accepted entry suppresses re-entry (suppressed entries are
  counted, never dropped silently).

Every observable transition is written to an append-only ledger whose event
identities are canonical JSON + SHA-256 of the full run/plugin/arm/params/
Universe/input identity. ``state_snapshot()`` derives the per-chain summary
from that ledger; entries are never rewritten after they are appended. An open
chain at run end stays explicitly open (``PENDING_AT_RUN_END``) with its
current stage and observation boundary instead of being assigned a fabricated
terminal state.

The plugin emits ENTRY research events only. It has no portfolio, exit or
tradability semantics.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

from nooshare_core.strategy.experiments.change_point import CusumTracker
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.thesis import (
    DecisionBatch,
    Thesis,
    params_sha256,
    quantize_score,
)
from nooshare_core.strategy.theses.zscore_activity_price.params import (
    ZScoreActivityPriceParams,
)

ACTIVITY_COLUMN = "turnover_log_robust_z"
RETURN_COLUMN = "residual_return_robust_z"
BASELINE_COLUMN = "close_zscore"

ChainStage = Literal["await_activity", "await_price_from_z", "await_price"]

TerminalState = Literal[
    "PRICE_CONFIRMED",
    "ACTIVITY_ONSET",
    "Z_ENTRY",
    "ACTIVITY_TIMEOUT",
    "PRICE_TIMEOUT",
    "OPPOSING_PRICE_EVENT",
    "DATA_BLOCKED",
]
_TERMINAL_STATES: tuple[TerminalState, ...] = (
    "PRICE_CONFIRMED",
    "ACTIVITY_ONSET",
    "Z_ENTRY",
    "ACTIVITY_TIMEOUT",
    "PRICE_TIMEOUT",
    "OPPOSING_PRICE_EVENT",
    "DATA_BLOCKED",
)

_EVIDENCE_SCHEMA = "cpo-event-evidence-v1"
_DIGEST_FIELDS = ("event_evidence_sha256", "canonical_evidence_sha256")


def _iso(day: date | None) -> str | None:
    return None if day is None else day.isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


@dataclass
class _Chain:
    """One open candidate chain of a listing (at most one per listing)."""

    stage: ChainStage
    z_date: date | None
    activity_date: date | None = None
    # Stage-day observations kept with the chain identity (not the confirmation day).
    z_value: float | None = None
    activity_value: float | None = None
    opposing_price: bool = False
    event_id: str = ""
    listing_id: str = ""
    origin_event_type: str = "Z_CANDIDATE"
    origin_date: date | None = None
    activity_lag: int | None = None


@dataclass
class _ListingState:
    activity_cusum: CusumTracker | None
    return_cusum: CusumTracker | None
    # Previous official day's Top-N membership: None = UNKNOWN.
    in_top_n: bool | None = None
    chain: _Chain | None = None
    # Day 0 of the refractory period (ZCandidate day, or Activity onset for AP).
    refractory_from: date | None = None


@dataclass(frozen=True)
class _Event:
    listing_id: str
    score: float
    reason: str
    event_id: str  # parent chain id


def _crossed_positive(point_direction: str | None) -> bool:
    return point_direction in ("positive", "both")


def _crossed_negative(point_direction: str | None) -> bool:
    return point_direction in ("negative", "both")


def _empty_run_context() -> dict[str, Any]:
    return {
        "experiment_id": None,
        "variant_id": None,
        "universe_manifest": {},
        "universe_dataset_id": None,
        "universe_membership_hash": None,
        "universe_listing_ids": [],
        "cohort_start_date": None,
        "cohort_end_date": None,
        "driven_start_date": None,
        "driven_end_date": None,
        "warmup_days": 0,
        "input_fingerprints": [],
        "research_plan_sha256": None,
        "identity_completeness": None,
        "source_product": None,
        "exit_policy": None,
        "strategy_repo_commit_hash": None,
        "plugin_artifact_sha256": None,
        "contract_version": None,
        "published_start_date": None,
    }


class ZScoreActivityPriceThesis(Thesis):
    """Stage-chain event study; streaming and batch replay share this code path."""

    NAME = "ZScore Activity Price Stages"
    PLUGIN_ID = "zscore-activity-price"
    PLUGIN_VERSION = "0.1.0"

    def __init__(
        self,
        strategy_run_id: str,
        params: ZScoreActivityPriceParams | None = None,
    ) -> None:
        super().__init__(strategy_run_id)
        self.params = params if params is not None else ZScoreActivityPriceParams()
        self._params_canonical = self.params.canonical()
        self._params_sha = params_sha256(self._params_canonical)
        self._run_context = _empty_run_context()
        self._states: dict[str, _ListingState] = {}
        self._feature_status_counts: dict[str, dict[str, int]] = {
            column: {} for column in self.params.columns
        }
        self._emitted_signals = 0
        self._decision_days = 0
        self._last_decision_day: date | None = None
        self._z_entries = 0
        self._z_suppressed = 0
        self._ap_suppressed = 0
        self._activity_onsets = 0
        self._same_day_activity = 0
        self._same_day_price = 0
        self._repeated_activity = 0
        self._opposing_price_crossings = 0
        self._terminal: dict[str, int] = {name: 0 for name in _TERMINAL_STATES}
        # Append-only evidence ledger. Records are appended once and never edited.
        self._ledger: list[dict[str, Any]] = []
        self._sequence_counts: dict[str, int] = {}
        self._published_window_started = False
        self._published_window_pending = False
        self._published_window_start_date: date | None = None
        self._open_chains_at_boundary: list[dict[str, Any]] = []

    # ----------------------------------------------------------- run identity
    def bind_run_context(
        self,
        *,
        experiment_id: str | None = None,
        variant_id: str | None = None,
        universe_manifest: dict[str, Any] | None = None,
        universe_dataset_id: str | None = None,
        universe_membership_hash: str | None = None,
        universe_content_hash: str | None = None,
        universe_listing_ids: tuple[str, ...] | list[str] | None = None,
        cohort_start_date: date | None = None,
        cohort_end_date: date | None = None,
        driven_start_date: date | None = None,
        driven_end_date: date | None = None,
        warmup_days: int = 0,
        input_fingerprints: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
        research_plan_sha256: str | None = None,
        identity_completeness: str | None = None,
        source_product: str | None = None,
        exit_policy: str | None = None,
        strategy_repo_commit_hash: str | None = None,
        plugin_artifact_sha256: str | None = None,
        contract_version: str | None = None,
    ) -> None:
        """Freeze the exact StrategyRun identity before the first decision.

        Called by GenerateSignalRun after Preflight has resolved params,
        Universe identity, windows and consumed-input fingerprints. Events are
        identity-bound to this snapshot; binding after any decision is refused
        because it would silently change historical event identities.
        """
        if self._decision_days or self._ledger:
            raise ValueError("run identity must be bound before the first decision day")
        manifest = dict(universe_manifest or {})
        membership_hash = universe_membership_hash or universe_content_hash
        if membership_hash is None:
            membership_hash = manifest.get("membership_content_hash") or manifest.get(
                "content_hash"
            )
        dataset_id = universe_dataset_id
        if dataset_id is None:
            dataset_id = manifest.get("universe_dataset_id")
        if dataset_id is not None:
            dataset_id = str(dataset_id)
        listing_ids = tuple(sorted(str(item) for item in (universe_listing_ids or ())))
        if not listing_ids and manifest.get("listing_ids"):
            listing_ids = tuple(sorted(str(item) for item in manifest["listing_ids"]))
        fingerprints = _jsonable_list(input_fingerprints)
        self._run_context = {
            "experiment_id": experiment_id,
            "variant_id": variant_id,
            "universe_manifest": manifest,
            "universe_dataset_id": dataset_id,
            "universe_membership_hash": membership_hash,
            "universe_listing_ids": list(listing_ids),
            "cohort_start_date": _iso(cohort_start_date),
            "cohort_end_date": _iso(cohort_end_date),
            "driven_start_date": _iso(driven_start_date),
            "driven_end_date": _iso(driven_end_date),
            "warmup_days": warmup_days,
            "input_fingerprints": fingerprints,
            "research_plan_sha256": research_plan_sha256,
            "identity_completeness": identity_completeness,
            "source_product": source_product,
            "exit_policy": exit_policy,
            "strategy_repo_commit_hash": strategy_repo_commit_hash,
            "plugin_artifact_sha256": plugin_artifact_sha256,
            "contract_version": contract_version,
            "published_start_date": None,
        }

    def begin_published_window(self, day: date | None = None) -> None:
        """Mark the boundary between state-advancing warmup and published output.

        GenerateSignalRun invokes this immediately before the first decision day
        in the requested output window. Existing open chains and detector state
        are preserved; an explicit boundary ledger record snapshots open chains
        instead of inventing timeout or cohort rules for them.
        """
        if self._published_window_started:
            if day is not None and self._published_window_start_date not in (None, day):
                raise ValueError(
                    "published window was already begun on "
                    f"{self._published_window_start_date}"
                )
            return
        self._published_window_started = True
        self._published_window_start_date = day
        self._run_context["published_start_date"] = _iso(day)
        if day is not None:
            self._record_published_boundary(day)
        else:
            self._published_window_pending = True

    def _identity_payload(self) -> dict[str, Any]:
        ctx = self._run_context
        return {
            "strategy_run_id": self.strategy_run_id,
            "plugin_id": self.PLUGIN_ID,
            "plugin_version": self.PLUGIN_VERSION,
            "arm": self.params.arm,
            "params_sha256": self._params_sha,
            "experiment_id": ctx["experiment_id"],
            "variant_id": ctx["variant_id"],
            "universe": {
                "universe_dataset_id": ctx["universe_dataset_id"],
                "membership_sha256": ctx["universe_membership_hash"],
                "manifest_sha256": (
                    _sha256_json(ctx["universe_manifest"])
                    if ctx["universe_manifest"]
                    else None
                ),
            },
            "input_fingerprints_sha256": _sha256_json(ctx["input_fingerprints"]),
            "cohort": {
                "start_date": ctx["cohort_start_date"],
                "end_date": ctx["cohort_end_date"],
            },
            "driven": {
                "start_date": ctx["driven_start_date"],
                "end_date": ctx["driven_end_date"],
            },
            "warmup_days": ctx["warmup_days"],
            "research_plan_sha256": ctx["research_plan_sha256"],
            "identity_completeness": ctx["identity_completeness"],
            "source_product": ctx["source_product"],
            "exit_policy": ctx["exit_policy"],
            "strategy_repo_commit_hash": ctx["strategy_repo_commit_hash"],
            "plugin_artifact_sha256": ctx["plugin_artifact_sha256"],
            "contract_version": ctx["contract_version"],
            "universe_listing_ids_sha256": _sha256_json(ctx["universe_listing_ids"]),
        }

    def _make_event_id(
        self,
        kind: str,
        listing_id: str,
        day: date,
        *,
        chain_id: str | None = None,
        reason: str | None = None,
        extra: dict[str, Any] | None = None,
        sequence: bool = False,
    ) -> str:
        base: dict[str, Any] = {
            "kind": kind,
            "identity": self._identity_payload(),
            "listing_id": listing_id,
            "event_date": day.isoformat(),
            "chain_id": chain_id,
            "reason": reason,
            "extra": extra or {},
        }
        if sequence:
            key = _canonical_json(base)
            occurrence = self._sequence_counts.get(key, 0) + 1
            self._sequence_counts[key] = occurrence
            base["sequence"] = occurrence
        return _sha256_json(base)

    def _current_window(self) -> str:
        return "published" if self._published_window_started else "warmup"

    def _append_record(self, record: dict[str, Any]) -> dict[str, Any]:
        ctx = self._run_context
        full: dict[str, Any] = {
            "strategy_run_id": self.strategy_run_id,
            "plugin_id": self.PLUGIN_ID,
            "plugin_version": self.PLUGIN_VERSION,
            "arm": self.params.arm,
            "params_sha256": self._params_sha,
            "experiment_id": ctx["experiment_id"],
            "variant_id": ctx["variant_id"],
            "universe_dataset_id": ctx["universe_dataset_id"],
            "universe_membership_hash": ctx["universe_membership_hash"],
            "input_fingerprints_sha256": _sha256_json(ctx["input_fingerprints"]),
            "window": self._current_window(),
            "ledger_index": len(self._ledger),
            **record,
        }
        self._ledger.append(_jsonable(full))
        return self._ledger[-1]

    def _append_stage(
        self,
        *,
        chain_id: str,
        listing_id: str,
        day: date,
        stage: str,
        origin: str,
        origin_date: date,
        z_date: date | None,
        activity_date: date | None = None,
        price_confirmation_date: date | None = None,
        z_value: float | None = None,
        activity_value: float | None = None,
        price_value: float | None = None,
        activity_lag: int | None = None,
        price_lag: int | None = None,
        opposing_price: bool = False,
        signal_emitted: bool = False,
        signal_stage: str | None = None,
        signal_date: date | None = None,
    ) -> str:
        event_id = self._make_event_id(
            stage,
            listing_id,
            day,
            chain_id=chain_id,
            extra={"stage": stage},
        )
        self._append_record(
            {
                "event_id": event_id,
                "event_type": stage,
                "category": "stage",
                "stage": stage,
                "chain_id": chain_id,
                "listing_id": listing_id,
                "event_date": day.isoformat(),
                "is_chain_origin": stage == origin,
                "chain_origin": origin,
                "chain_origin_date": origin_date.isoformat(),
                "z_date": _iso(z_date),
                "z_candidate_date": _iso(z_date),
                "activity_date": _iso(activity_date),
                "activity_onset_date": _iso(activity_date),
                "price_confirmation_date": _iso(price_confirmation_date),
                "z_value": _finite(z_value),
                "activity_value": _finite(activity_value),
                "price_value": _finite(price_value),
                "activity_lag": activity_lag,
                "price_lag": price_lag,
                "opposing_price": opposing_price,
                "signal_emitted": signal_emitted,
                "signal_stage": signal_stage,
                "signal_date": _iso(signal_date),
                "reason": f"stage:{stage}",
            }
        )
        return event_id

    def _append_terminal(
        self,
        *,
        chain_id: str,
        listing_id: str,
        day: date,
        terminal_status: str,
        opposing_price: bool = False,
        reason: str | None = None,
    ) -> str:
        event_id = self._make_event_id(
            terminal_status,
            listing_id,
            day,
            chain_id=chain_id,
            reason=reason,
            extra={"category": "terminal"},
        )
        self._append_record(
            {
                "event_id": event_id,
                "event_type": terminal_status,
                "category": "terminal",
                "chain_id": chain_id,
                "listing_id": listing_id,
                "event_date": day.isoformat(),
                "terminal_status": terminal_status,
                "terminal_date": day.isoformat(),
                "opposing_price": opposing_price,
                "reason": reason or f"terminal:{terminal_status}",
                "signal_emitted": False,
            }
        )
        return event_id

    def _record_diagnostic(
        self,
        event_type: str,
        listing_id: str,
        day: date,
        *,
        chain_id: str | None = None,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
        category: str = "diagnostic",
    ) -> str:
        event_id = self._make_event_id(
            event_type,
            listing_id,
            day,
            chain_id=chain_id,
            reason=reason,
            extra=details or {},
            sequence=True,
        )
        self._append_record(
            {
                "event_id": event_id,
                "event_type": event_type,
                "category": category,
                "chain_id": chain_id,
                "listing_id": listing_id,
                "event_date": day.isoformat(),
                "reason": reason,
                "details": details or {},
            }
        )
        return event_id

    def _record_published_boundary(self, day: date) -> None:
        open_chains: list[dict[str, Any]] = []
        for listing_id, state in sorted(self._states.items()):
            chain = state.chain
            if chain is None:
                continue
            open_chains.append(
                {
                    "listing_id": listing_id,
                    "chain_id": chain.event_id,
                    "stage": chain.stage,
                    "origin_event_type": chain.origin_event_type,
                    "origin_date": _iso(chain.origin_date),
                    "z_date": _iso(chain.z_date),
                    "activity_date": _iso(chain.activity_date),
                    "opposing_price": chain.opposing_price,
                }
            )
        self._open_chains_at_boundary = open_chains
        prior = (
            None
            if self._last_decision_day is None or self._last_decision_day >= day
            else self._last_decision_day
        )
        # The boundary is a run-level observation; use a reserved non-listing id.
        event_id = self._make_event_id(
            "PUBLISHED_WINDOW_BOUNDARY",
            "__RUN__",
            day,
            extra={"open_chain_count": len(open_chains)},
        )
        self._append_record(
            {
                "event_id": event_id,
                "event_type": "PUBLISHED_WINDOW_BOUNDARY",
                "category": "boundary",
                "listing_id": "__RUN__",
                "event_date": day.isoformat(),
                "reason": "WARMUP_TO_PUBLISHED",
                "details": {
                    "warmup_end_date": _iso(prior),
                    "published_start_date": day.isoformat(),
                    "open_chain_count": len(open_chains),
                    "open_chains": open_chains,
                },
            }
        )

    def _new_state(self) -> _ListingState:
        params = self.params
        return _ListingState(
            activity_cusum=(
                CusumTracker(
                    allowance=params.cusum_allowance,
                    threshold=params.cusum_threshold,
                    missing_policy="reset",
                    reset_after_alarm=True,
                )
                if params.needs_activity
                else None
            ),
            return_cusum=(
                CusumTracker(
                    allowance=params.cusum_allowance,
                    threshold=params.cusum_threshold,
                    missing_policy="reset",
                    reset_after_alarm=True,
                )
                if params.needs_return
                else None
            ),
        )

    def _make_chain_id(
        self, listing_id: str, origin: str, origin_date: date
    ) -> str:
        return _sha256_json(
            {
                "kind": "CHAIN",
                "identity": self._identity_payload(),
                "listing_id": listing_id,
                "origin_event_type": origin,
                "origin_date": origin_date.isoformat(),
            }
        )

    # ------------------------------------------------------------------ day
    def generate_decision(self, context: ThesisContext) -> DecisionBatch:
        day = context.as_of_date
        if self._last_decision_day is not None and day <= self._last_decision_day:
            raise ValueError(
                f"stage-study days must be strictly increasing: "
                f"{day} after {self._last_decision_day}"
            )
        if self._published_window_pending:
            self._published_window_pending = False
            self._published_window_start_date = day
            self._run_context["published_start_date"] = day.isoformat()
            self._record_published_boundary(day)
        self._last_decision_day = day
        self._decision_days += 1
        params = self.params

        members = set(context.listing_ids)
        tradable = sorted(context.tradable_listings())
        tradable_set = set(tradable)
        events: list[_Event] = []

        # Stage 1 cross-section: today's Top-N set over tradable members with a
        # finite close_zscore above threshold. Ties break on listing_id.
        membership: dict[str, bool] = {}
        baseline_values: dict[str, float] = {}
        if params.needs_zscore:
            above: dict[str, float] = {}
            for listing_id in tradable:
                value = context.feature(listing_id, BASELINE_COLUMN)
                self._record_feature_status(
                    BASELINE_COLUMN, context.feature_status(listing_id, BASELINE_COLUMN)
                )
                if value is None or not math.isfinite(value):
                    continue
                membership[listing_id] = False
                baseline_values[listing_id] = value
                if value > params.baseline_threshold:
                    above[listing_id] = value
            ranked = sorted(above.items(), key=lambda item: (-item[1], item[0]))
            for listing_id, _ in ranked[: params.top_n]:
                membership[listing_id] = True

        for listing_id in tradable:
            state = self._states.get(listing_id)
            if state is None:
                state = self._new_state()
                self._states[listing_id] = state

            amount_value = (
                context.feature(listing_id, ACTIVITY_COLUMN) if params.needs_activity else None
            )
            return_value = (
                context.feature(listing_id, RETURN_COLUMN) if params.needs_return else None
            )
            if params.needs_activity:
                self._record_feature_status(
                    ACTIVITY_COLUMN, context.feature_status(listing_id, ACTIVITY_COLUMN)
                )
            if params.needs_return:
                self._record_feature_status(
                    RETURN_COLUMN, context.feature_status(listing_id, RETURN_COLUMN)
                )

            # Detectors update continuously for every tradable member.
            activity_point = (
                state.activity_cusum.update(amount_value)
                if state.activity_cusum is not None
                else None
            )
            return_point = (
                state.return_cusum.update(return_value)
                if state.return_cusum is not None
                else None
            )
            activity_positive = _crossed_positive(
                None if activity_point is None else activity_point.direction
            )
            return_positive = _crossed_positive(
                None if return_point is None else return_point.direction
            )
            return_negative = _crossed_negative(
                None if return_point is None else return_point.direction
            )

            baseline_value = baseline_values.get(listing_id)

            # ---- entry events (before the chain advances on the same day) ----
            if params.needs_zscore:
                current = membership.get(listing_id)
                previous = state.in_top_n
                state.in_top_n = current
                if current is True and previous is False:
                    self._z_entries += 1
                    if state.chain is not None:
                        self._z_suppressed += 1
                        self._record_diagnostic(
                            "SUPPRESSED_Z_CANDIDATE",
                            listing_id,
                            day,
                            reason="OPEN_CHAIN",
                            details={
                                "z_candidate_date": day.isoformat(),
                                "z_value": _finite(baseline_value),
                                "open_chain_id": state.chain.event_id,
                                "open_chain_stage": state.chain.stage,
                                "refractory_from": _iso(state.refractory_from),
                                "refractory_days": params.refractory_days,
                            },
                            category="suppressed",
                        )
                    elif self._in_refractory(state, day, context):
                        self._z_suppressed += 1
                        self._record_diagnostic(
                            "SUPPRESSED_Z_CANDIDATE",
                            listing_id,
                            day,
                            reason="REFRACTORY",
                            details={
                                "z_candidate_date": day.isoformat(),
                                "z_value": _finite(baseline_value),
                                "refractory_from": _iso(state.refractory_from),
                                "refractory_days": params.refractory_days,
                            },
                            category="suppressed",
                        )
                    else:
                        self._accept_z_candidate(
                            listing_id, state, day, events, baseline_value
                        )
                if (
                    params.needs_activity
                    and activity_positive
                    and state.chain is None
                    and current is not True
                ):
                    self._record_diagnostic(
                        "ACTIVITY_CROSSING_WITHOUT_OPEN_CHAIN",
                        listing_id,
                        day,
                        details={"activity_value": _finite(amount_value)},
                    )
            elif activity_positive and state.chain is None:
                if self._in_refractory(state, day, context):
                    self._ap_suppressed += 1
                    self._record_diagnostic(
                        "SUPPRESSED_ACTIVITY_ONSET",
                        listing_id,
                        day,
                        reason="REFRACTORY",
                        details={
                            "activity_date": day.isoformat(),
                            "activity_value": _finite(amount_value),
                            "refractory_from": _iso(state.refractory_from),
                            "refractory_days": params.refractory_days,
                        },
                        category="suppressed",
                    )
                else:
                    self._accept_activity_onset(
                        listing_id, state, day, amount_value
                    )

            if (
                params.needs_return
                and state.chain is None
                and (return_positive or return_negative)
            ):
                self._record_diagnostic(
                    "PRICE_CROSSING_WITHOUT_OPEN_CHAIN",
                    listing_id,
                    day,
                    details={
                        "residual_value": _finite(return_value),
                        "positive": return_positive,
                        "negative": return_negative,
                    },
                )

            # ---- chain progress on today's crossings ----
            if state.chain is not None:
                self._advance_chain(
                    listing_id,
                    state,
                    day,
                    context,
                    activity_positive=activity_positive,
                    return_positive=return_positive,
                    return_negative=return_negative,
                    events=events,
                    amount_value=amount_value,
                    return_value=return_value,
                    baseline_value=baseline_value,
                )

        # Members without a bar today: no detector update, but the membership
        # state becomes UNKNOWN and open chains keep advancing on the calendar.
        for listing_id, state in self._states.items():
            if listing_id in tradable_set:
                continue
            if params.needs_zscore:
                state.in_top_n = None
            if state.chain is None:
                continue
            if listing_id not in members:
                chain = state.chain
                self._record_diagnostic(
                    "CHAIN_DATA_BLOCKED",
                    listing_id,
                    day,
                    chain_id=chain.event_id,
                    reason="UNIVERSE_MEMBERSHIP_UNAVAILABLE",
                    details={
                        "stage": chain.stage,
                        "z_date": _iso(chain.z_date),
                        "activity_date": _iso(chain.activity_date),
                    },
                )
                self._finish_chain(state, "DATA_BLOCKED", day=day)
                continue
            self._advance_chain(
                listing_id,
                state,
                day,
                context,
                activity_positive=False,
                return_positive=False,
                return_negative=False,
                events=events,
                amount_value=None,
                return_value=None,
                baseline_value=None,
            )

        events.sort(key=lambda event: (-event.score, event.listing_id))
        selections = tuple(
            Selection(
                signal_date=day,
                listing_id=event.listing_id,
                rank=rank,
                score=quantize_score(event.score),
            )
            for rank, event in enumerate(events, start=1)
        )
        signals = tuple(
            Signal(
                strategy_run_id=self.strategy_run_id,
                listing_id=event.listing_id,
                signal_date=day,
                action=SignalAction.ENTRY,
                score=quantize_score(event.score),
                reason=event.reason,
            )
            for event in events
        )
        self._emitted_signals += len(signals)
        return DecisionBatch(selections=selections, signals=signals)

    def generate_signals(self, context: ThesisContext) -> tuple[Signal, ...]:
        """Legacy Protocol adapter; GenerateSignalRun uses generate_decision."""
        return self.generate_decision(context).signals

    # ------------------------------------------------------------ internals
    def _in_refractory(self, state: _ListingState, day: date, context: ThesisContext) -> bool:
        if state.refractory_from is None:
            return False
        return context.trading_days_since(state.refractory_from) <= self.params.refractory_days

    def _accept_z_candidate(
        self,
        listing_id: str,
        state: _ListingState,
        day: date,
        events: list[_Event],
        baseline_value: float | None,
    ) -> None:
        state.refractory_from = day
        arm = self.params.arm
        chain_id = self._make_chain_id(listing_id, "Z_CANDIDATE", day)
        emits = arm == "Z"
        self._append_stage(
            chain_id=chain_id,
            listing_id=listing_id,
            day=day,
            stage="Z_CANDIDATE",
            origin="Z_CANDIDATE",
            origin_date=day,
            z_date=day,
            z_value=baseline_value,
            signal_emitted=emits,
            signal_stage="Z_CANDIDATE" if emits else None,
            signal_date=day if emits else None,
        )
        if arm == "Z":
            self._append_terminal(
                chain_id=chain_id,
                listing_id=listing_id,
                day=day,
                terminal_status="Z_ENTRY",
            )
            self._terminal["Z_ENTRY"] += 1
            events.append(
                _Event(
                    listing_id=listing_id,
                    score=baseline_value if baseline_value is not None else 0.0,
                    reason=self._reason("Z", z=day, baseline=baseline_value),
                    event_id=chain_id,
                )
            )
        elif arm == "ZP":
            state.chain = _Chain(
                stage="await_price_from_z",
                z_date=day,
                z_value=baseline_value,
                event_id=chain_id,
                origin_event_type="Z_CANDIDATE",
                origin_date=day,
                listing_id=listing_id,
            )
        else:  # ZA / ZAP
            state.chain = _Chain(
                stage="await_activity",
                z_date=day,
                z_value=baseline_value,
                event_id=chain_id,
                origin_event_type="Z_CANDIDATE",
                origin_date=day,
                listing_id=listing_id,
            )

    def _accept_activity_onset(
        self,
        listing_id: str,
        state: _ListingState,
        day: date,
        amount_value: float | None,
    ) -> None:
        state.refractory_from = day
        chain_id = self._make_chain_id(listing_id, "ACTIVITY_ONSET", day)
        self._append_stage(
            chain_id=chain_id,
            listing_id=listing_id,
            day=day,
            stage="ACTIVITY_ONSET",
            origin="ACTIVITY_ONSET",
            origin_date=day,
            z_date=None,
            activity_date=day,
            activity_value=amount_value,
            signal_emitted=False,
        )
        state.chain = _Chain(
            stage="await_price",
            z_date=None,
            activity_date=day,
            activity_value=amount_value,
            event_id=chain_id,
            origin_event_type="ACTIVITY_ONSET",
            origin_date=day,
            listing_id=listing_id,
        )
        self._activity_onsets += 1

    def _advance_chain(
        self,
        listing_id: str,
        state: _ListingState,
        day: date,
        context: ThesisContext,
        *,
        activity_positive: bool,
        return_positive: bool,
        return_negative: bool,
        events: list[_Event],
        amount_value: float | None,
        return_value: float | None,
        baseline_value: float | None,
    ) -> None:
        params = self.params
        chain = state.chain
        if chain is None:
            return
        if chain.stage == "await_activity":
            assert chain.z_date is not None
            anchor, window = chain.z_date, params.z_to_activity_window_days
        elif chain.stage == "await_price_from_z":
            assert chain.z_date is not None
            anchor, window = chain.z_date, params.z_to_price_window_days
        else:
            assert chain.activity_date is not None
            anchor, window = chain.activity_date, params.activity_to_price_window_days
        lag = context.trading_days_since(anchor)

        if lag > window:
            if chain.stage == "await_activity":
                self._finish_chain(state, "ACTIVITY_TIMEOUT", day=day)
            elif chain.opposing_price:
                self._finish_chain(state, "OPPOSING_PRICE_EVENT", day=day)
            else:
                self._finish_chain(state, "PRICE_TIMEOUT", day=day)
            return

        if chain.stage == "await_activity":
            if return_positive or return_negative:
                self._record_diagnostic(
                    "PRICE_CROSSING_BEFORE_ONSET",
                    listing_id,
                    day,
                    chain_id=chain.event_id,
                    details={
                        "positive": return_positive,
                        "negative": return_negative,
                        "residual_value": _finite(return_value),
                    },
                )
            if not activity_positive:
                return
            if lag == 0:
                # Same-day Activity crossing: a sensitivity observation, never
                # the onset of this candidate.
                self._same_day_activity += 1
                self._record_diagnostic(
                    "SAME_DAY_ACTIVITY_CROSSING",
                    listing_id,
                    day,
                    chain_id=chain.event_id,
                    details={
                        "z_candidate_date": _iso(chain.z_date),
                        "activity_value": _finite(amount_value),
                        "lag": lag,
                    },
                )
                return
            chain.activity_date = day
            chain.activity_value = amount_value
            chain.activity_lag = lag
            chain.stage = "await_price"
            emits = params.arm == "ZA"
            self._append_stage(
                chain_id=chain.event_id,
                listing_id=listing_id,
                day=day,
                stage="ACTIVITY_ONSET",
                origin="Z_CANDIDATE",
                origin_date=chain.origin_date or chain.z_date or day,
                z_date=chain.z_date,
                activity_date=day,
                activity_value=amount_value,
                activity_lag=lag,
                signal_emitted=emits,
                signal_stage="ACTIVITY_ONSET" if emits else None,
                signal_date=day if emits else None,
            )
            self._activity_onsets += 1
            if params.arm == "ZA":
                self._finish_chain(state, "ACTIVITY_ONSET", day=day)
                events.append(
                    _Event(
                        listing_id=listing_id,
                        score=amount_value if amount_value is not None else 0.0,
                        reason=self._reason(
                            "ZA",
                            z=chain.z_date,
                            a=day,
                            activity_lag=lag,
                            activity=chain.activity_value,
                            baseline=chain.z_value,
                        ),
                        event_id=chain.event_id,
                    )
                )
                return
            # ZAP continues into the price stage; a same-day price crossing
            # on the onset day is counted below and is not a confirmation.
            lag = 0

        # await_price / await_price_from_z
        if chain.stage == "await_price" and activity_positive and lag != 0:
            # Repeated Activity observation after the onset day: the first onset
            # date never moves and no second candidate is created.
            self._repeated_activity += 1
            self._record_diagnostic(
                "REPEATED_ACTIVITY_CROSSING",
                listing_id,
                day,
                chain_id=chain.event_id,
                details={
                    "activity_onset_date": _iso(chain.activity_date),
                    "activity_value": _finite(amount_value),
                    "lag": lag,
                },
            )
        if lag == 0 and (return_positive or return_negative):
            # Same-day Price crossing on the stage anchor is a sensitivity
            # observation, never a confirmation or an opposing signal.
            self._same_day_price += 1
            self._record_diagnostic(
                "SAME_DAY_PRICE_CROSSING",
                listing_id,
                day,
                chain_id=chain.event_id,
                details={
                    "stage": chain.stage,
                    "anchor_date": _iso(anchor),
                    "residual_value": _finite(return_value),
                    "positive": return_positive,
                    "negative": return_negative,
                    "lag": lag,
                },
            )
            return
        if return_negative:
            chain.opposing_price = True
            self._opposing_price_crossings += 1
            self._record_diagnostic(
                "OPPOSING_PRICE_CROSSING",
                listing_id,
                day,
                chain_id=chain.event_id,
                details={
                    "residual_value": _finite(return_value),
                    "stage": chain.stage,
                    "lag": lag,
                },
            )
        if not return_positive:
            return
        activity_lag: int | None = None
        if chain.z_date is not None and chain.activity_date is not None:
            activity_lag = context.trading_days_since(chain.z_date) - lag
        self._append_stage(
            chain_id=chain.event_id,
            listing_id=listing_id,
            day=day,
            stage="PRICE_CONFIRMATION",
            origin=chain.origin_event_type,
            origin_date=chain.origin_date or chain.z_date or chain.activity_date or day,
            z_date=chain.z_date,
            activity_date=chain.activity_date,
            price_confirmation_date=day,
            z_value=chain.z_value,
            activity_value=chain.activity_value,
            price_value=return_value,
            activity_lag=activity_lag if activity_lag is not None else chain.activity_lag,
            price_lag=lag,
            opposing_price=chain.opposing_price,
            signal_emitted=True,
            signal_stage="PRICE_CONFIRMATION",
            signal_date=day,
        )
        self._finish_chain(state, "PRICE_CONFIRMED", day=day)
        events.append(
            _Event(
                listing_id=listing_id,
                score=return_value if return_value is not None else 0.0,
                reason=self._reason(
                    params.arm,
                    z=chain.z_date,
                    a=chain.activity_date,
                    activity_lag=activity_lag,
                    price_lag=lag,
                    activity=chain.activity_value,
                    residual=return_value,
                    baseline=chain.z_value,
                    opposing=chain.opposing_price,
                ),
                event_id=chain.event_id,
            )
        )

    def _finish_chain(
        self, state: _ListingState, terminal: TerminalState, *, day: date
    ) -> None:
        chain = state.chain
        if chain is None:
            return
        self._append_terminal(
            chain_id=chain.event_id,
            listing_id=chain.listing_id,
            day=day,
            terminal_status=terminal,
            opposing_price=chain.opposing_price,
            reason=f"terminal:{terminal}",
        )
        state.chain = None
        self._terminal[terminal] += 1


    def _reason(
        self,
        arm: str,
        *,
        z: date | None = None,
        a: date | None = None,
        activity_lag: int | None = None,
        price_lag: int | None = None,
        activity: float | None = None,
        residual: float | None = None,
        baseline: float | None = None,
        opposing: bool = False,
    ) -> str:
        parts = [f"zscore_activity_price:{arm}"]
        if z is not None:
            parts.append(f"z={z.isoformat()}")
        if a is not None:
            parts.append(f"a={a.isoformat()}")
        if activity_lag is not None:
            parts.append(f"activity_lag={activity_lag}")
        if price_lag is not None:
            parts.append(f"price_lag={price_lag}")
        if activity is not None:
            parts.append(f"activity_z={activity:.4f}")
        if residual is not None:
            parts.append(f"residual_z={residual:.4f}")
        if baseline is not None:
            parts.append(f"baseline_z={baseline:.4f}")
        parts.append(f"opposing={int(opposing)}")
        return ":".join(parts)

    def _record_feature_status(self, column: str, status: str | None) -> None:
        counts = self._feature_status_counts.setdefault(column, {})
        key = status if status is not None else "unobserved"
        counts[key] = counts.get(key, 0) + 1

    @staticmethod
    def _cusum_state(tracker: CusumTracker | None) -> dict[str, object] | None:
        if tracker is None:
            return None
        return {
            "positive": tracker.positive,
            "negative": tracker.negative,
            "index": tracker.index,
        }

    def _evidence_digest(self, evidence: dict[str, Any]) -> str:
        payload = {key: value for key, value in evidence.items() if key not in _DIGEST_FIELDS}
        return _sha256_json(payload)

    def _chain_summaries(self) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for record in self._ledger:
            chain_id = record.get("chain_id")
            if chain_id:
                grouped.setdefault(str(chain_id), []).append(record)
        summaries: list[dict[str, Any]] = []
        boundary_open_ids = {
            str(item.get("chain_id"))
            for item in self._open_chains_at_boundary
            if isinstance(item, dict)
        }
        for chain_id, records in grouped.items():
            stage_records = [
                item for item in records if item.get("category") == "stage"
            ]
            origin = next(
                (item for item in stage_records if item.get("is_chain_origin")),
                stage_records[0] if stage_records else {},
            )
            if not origin:
                continue
            terminal_records = [
                item for item in records if item.get("category") == "terminal"
            ]
            diagnostics = [
                item for item in records if item.get("category") == "diagnostic"
            ]
            by_stage = {str(item.get("stage")): item for item in stage_records}
            z_record = by_stage.get("Z_CANDIDATE", {})
            activity_record = by_stage.get("ACTIVITY_ONSET", {})
            price_record = by_stage.get("PRICE_CONFIRMATION", {})
            signal_record = next(
                (item for item in stage_records if item.get("signal_emitted")),
                None,
            )
            terminal = terminal_records[-1] if terminal_records else {}
            open_at_end = not terminal
            origin_window = origin.get("window", "warmup")
            published_records = [
                item for item in records if item.get("window") == "published"
            ]
            crossed_boundary = (
                origin_window == "warmup"
                and (bool(published_records) or chain_id in boundary_open_ids)
                and self._published_window_start_date is not None
            )
            if open_at_end:
                terminal_status = "PENDING_AT_RUN_END"
                terminal_date = None
                current_stage = origin.get("stage", "Z_CANDIDATE")
                if activity_record:
                    current_stage = "AWAITING_PRICE_CONFIRMATION"
                elif origin.get("stage") == "Z_CANDIDATE":
                    current_stage = (
                        "AWAITING_PRICE_FROM_Z"
                        if self.params.arm == "ZP"
                        else "AWAITING_ACTIVITY_ONSET"
                    )
            else:
                terminal_status = str(
                    terminal.get("terminal_status", terminal.get("event_type"))
                )
                terminal_date = terminal.get("terminal_date")
                current_stage = str(terminal_status)
            z_date = (
                z_record.get("z_date")
                or activity_record.get("z_date")
                or origin.get("z_date")
                or origin.get("chain_origin_date")
                if origin.get("stage") == "Z_CANDIDATE"
                else None
            )
            activity_date = (
                activity_record.get("activity_date")
                or activity_record.get("activity_onset_date")
                or (
                    origin.get("activity_date")
                    if origin.get("stage") == "ACTIVITY_ONSET"
                    else None
                )
            )
            price_date = price_record.get("price_confirmation_date")
            summaries.append(
                {
                    "event_id": chain_id,
                    "chain_id": chain_id,
                    "event_type": "STAGE_CHAIN",
                    "strategy_family": self.PLUGIN_ID,
                    "strategy_run_id": self.strategy_run_id,
                    "plugin_id": self.PLUGIN_ID,
                    "plugin_version": self.PLUGIN_VERSION,
                    "arm": self.params.arm,
                    "params_sha256": self._params_sha,
                    "universe_dataset_id": self._run_context["universe_dataset_id"],
                    "universe_membership_hash": self._run_context[
                        "universe_membership_hash"
                    ],
                    "listing_id": origin.get("listing_id"),
                    "event_date": origin.get("event_date"),
                    "chain_origin": origin.get("chain_origin"),
                    "z_date": z_date,
                    "z_candidate_date": z_date,
                    "activity_date": activity_date,
                    "activity_onset_date": activity_date,
                    "price_confirmation_date": price_date,
                    "z_value": z_record.get("z_value", origin.get("z_value")),
                    "activity_value": activity_record.get(
                        "activity_value", origin.get("activity_value")
                    ),
                    "price_value": price_record.get("price_value"),
                    "activity_lag": activity_record.get(
                        "activity_lag", origin.get("activity_lag")
                    ),
                    "price_lag": price_record.get("price_lag"),
                    "opposing_price": bool(
                        price_record.get(
                            "opposing_price",
                            terminal.get("opposing_price", False),
                        )
                    ),
                    "same_day_activity_crossing": (
                        next(
                            (
                                item.get("event_date")
                                for item in diagnostics
                                if item.get("event_type")
                                == "SAME_DAY_ACTIVITY_CROSSING"
                            ),
                            None,
                        )
                    ),
                    "same_day_price_crossing": next(
                        (
                            item.get("event_date")
                            for item in diagnostics
                            if item.get("event_type") == "SAME_DAY_PRICE_CROSSING"
                        ),
                        None,
                    ),
                    "repeated_activity_crossing": any(
                        item.get("event_type") == "REPEATED_ACTIVITY_CROSSING"
                        for item in diagnostics
                    ),
                    "terminal_status": terminal_status,
                    "terminal_date": terminal_date,
                    "open_at_run_end": open_at_end,
                    "current_stage": current_stage,
                    "observed_through_date": _iso(self._last_decision_day),
                    "opened_window": origin_window,
                    "terminal_window": terminal.get("window") if terminal else None,
                    "crossed_published_boundary": crossed_boundary,
                    "signal_emitted": signal_record is not None,
                    "signal_date": (
                        None if signal_record is None else signal_record.get("signal_date")
                    ),
                    "signal_stage": (
                        None if signal_record is None else signal_record.get("signal_stage")
                    ),
                    "stage_event_ids": [
                        item.get("event_id") for item in stage_records
                    ],
                    "terminal_event_ids": [
                        item.get("event_id") for item in terminal_records
                    ],
                    "diagnostic_event_ids": [
                        item.get("event_id") for item in diagnostics
                    ],
                }
            )
        summaries.sort(
            key=lambda item: (
                str(item.get("event_date") or ""),
                str(item.get("listing_id") or ""),
                str(item.get("event_id") or ""),
            )
        )
        return summaries

    def state_snapshot(self) -> dict[str, object]:
        """Compact deterministic state counts + complete event evidence."""
        status_counts = {
            column: dict(sorted(counts.items()))
            for column, counts in sorted(self._feature_status_counts.items())
            if counts
        }
        digest = hashlib.sha256()
        open_chains = 0
        for listing_id, state in sorted(self._states.items()):
            chain = state.chain
            open_chains += chain is not None
            canonical_row = {
                "listing_id": listing_id,
                "in_top_n": state.in_top_n,
                "refractory_from": (
                    None if state.refractory_from is None else state.refractory_from.isoformat()
                ),
                "chain": None
                if chain is None
                else {
                    "stage": chain.stage,
                    "z_date": None if chain.z_date is None else chain.z_date.isoformat(),
                    "activity_date": (
                        None if chain.activity_date is None else chain.activity_date.isoformat()
                    ),
                    "opposing_price": chain.opposing_price,
                },
                "activity_cusum": self._cusum_state(state.activity_cusum),
                "return_cusum": self._cusum_state(state.return_cusum),
            }
            encoded = json.dumps(
                canonical_row, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        status_encoded = json.dumps(
            status_counts, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        digest.update(len(status_encoded).to_bytes(8, "big"))
        digest.update(status_encoded)

        chains = self._chain_summaries()
        records = sorted(
            self._ledger,
            key=lambda item: (
                str(item.get("event_date") or ""),
                str(item.get("listing_id") or ""),
                str(item.get("event_id") or ""),
            ),
        )
        open_chains_at_end = [item for item in chains if item.get("open_at_run_end")]
        ctx = self._run_context
        open_chain_records: list[dict[str, Any]] = []
        if self._last_decision_day is not None:
            for chain in open_chains_at_end:
                chain_id = str(chain["event_id"])
                listing_id = str(chain["listing_id"])
                stage = str(chain.get("current_stage"))
                event_id = _sha256_json(
                    {
                        "kind": "OPEN_CHAIN_AT_RUN_END",
                        "identity": self._identity_payload(),
                        "chain_id": chain_id,
                        "listing_id": listing_id,
                        "event_date": self._last_decision_day.isoformat(),
                        "stage": stage,
                    }
                )
                open_chain_records.append(
                    _jsonable(
                        {
                            "event_id": event_id,
                            "event_type": "OPEN_CHAIN_AT_RUN_END",
                            "category": "open_chain",
                            "chain_id": chain_id,
                            "listing_id": listing_id,
                            "event_date": self._last_decision_day.isoformat(),
                            "stage": stage,
                            "observed_through_date": self._last_decision_day.isoformat(),
                            "terminal_status": "PENDING_AT_RUN_END",
                            "reason": "RUN_END_OBSERVATION",
                            "strategy_run_id": self.strategy_run_id,
                            "plugin_id": self.PLUGIN_ID,
                            "plugin_version": self.PLUGIN_VERSION,
                            "arm": self.params.arm,
                            "params_sha256": self._params_sha,
                            "experiment_id": ctx["experiment_id"],
                            "variant_id": ctx["variant_id"],
                            "universe_dataset_id": ctx["universe_dataset_id"],
                            "universe_membership_hash": ctx["universe_membership_hash"],
                            "input_fingerprints_sha256": _sha256_json(
                                ctx["input_fingerprints"]
                            ),
                            "window": self._current_window(),
                        }
                    )
                )
        record_stream = sorted(
            [*records, *open_chain_records],
            key=lambda item: (
                str(item.get("event_date") or ""),
                str(item.get("listing_id") or ""),
                str(item.get("event_id") or ""),
            ),
        )
        diagnostics = [
            item
            for item in records
            if item.get("category") in ("diagnostic", "suppressed", "boundary")
        ]
        refractory_records = [
            item
            for item in records
            if item.get("category") == "suppressed"
            and item.get("reason") == "REFRACTORY"
        ]
        terminal_counts = dict(self._terminal)
        counts = {
            "chain_count": len(chains),
            "stage_event_count": sum(
                1 for item in records if item.get("category") == "stage"
            ),
            "terminal_event_count": sum(
                1 for item in records if item.get("category") == "terminal"
            ),
            "diagnostic_event_count": sum(
                1 for item in records if item.get("category") == "diagnostic"
            ),
            "suppressed_event_count": sum(
                1 for item in records if item.get("category") == "suppressed"
            ),
            "refractory_event_count": len(refractory_records),
            "boundary_event_count": sum(
                1 for item in records if item.get("category") == "boundary"
            ),
            "open_chain_count": len(open_chains_at_end),
            "open_chain_record_count": len(open_chain_records),
            "signal_emitted_count": sum(
                1 for item in chains if item.get("signal_emitted")
            ),
            "terminal_counts": terminal_counts,
        }
        boundary = {
            "begun": self._published_window_started,
            "published_start_date": (
                None
                if self._published_window_start_date is None
                else self._published_window_start_date.isoformat()
            ),
            "warmup_end_date": None,
            "open_chain_count": len(self._open_chains_at_boundary),
            "open_chains": list(self._open_chains_at_boundary),
        }
        # Preserve the last warmup decision date derived from ledger boundary.
        boundary_record = next(
            (
                item
                for item in self._ledger
                if item.get("event_type") == "PUBLISHED_WINDOW_BOUNDARY"
            ),
            None,
        )
        if boundary_record is not None:
            details = boundary_record.get("details")
            if isinstance(details, dict):
                boundary["warmup_end_date"] = details.get("warmup_end_date")
        ctx = self._run_context
        evidence: dict[str, Any] = {
            "schema_version": _EVIDENCE_SCHEMA,
            "strategy_family": self.PLUGIN_ID,
            "strategy_run_id": self.strategy_run_id,
            "plugin_id": self.PLUGIN_ID,
            "plugin_version": self.PLUGIN_VERSION,
            "arm": self.params.arm,
            "params": self._params_canonical,
            "params_sha256": self._params_sha,
            "experiment_id": ctx["experiment_id"],
            "variant_id": ctx["variant_id"],
            "universe_manifest": ctx["universe_manifest"],
            "universe_dataset_id": ctx["universe_dataset_id"],
            "universe_membership_hash": ctx["universe_membership_hash"],
            "universe_listing_ids": ctx["universe_listing_ids"],
            "cohort_window": {
                "start_date": ctx["cohort_start_date"],
                "end_date": ctx["cohort_end_date"],
            },
            "driven_window": {
                "start_date": ctx["driven_start_date"],
                "end_date": ctx["driven_end_date"],
            },
            "warmup_days": ctx["warmup_days"],
            "input_fingerprints": ctx["input_fingerprints"],
            "research_plan_sha256": ctx["research_plan_sha256"],
            "identity_completeness": ctx["identity_completeness"],
            "source_product": ctx["source_product"],
            "exit_policy": ctx["exit_policy"],
            "strategy_repo_commit_hash": ctx["strategy_repo_commit_hash"],
            "plugin_artifact_sha256": ctx["plugin_artifact_sha256"],
            "contract_version": ctx["contract_version"],
            "published_window_start_date": ctx["published_start_date"],
            "boundary": boundary,
            "events": chains,
            "event_records": record_stream,
            "ledger_sha256": _sha256_json(record_stream),
            "diagnostics": diagnostics,
            "refractory_records": refractory_records,
            "open_chains": open_chains_at_end,
            "open_chain_records": open_chain_records,
            "counts": counts,
            "chain_count": counts["chain_count"],
            "stage_event_count": counts["stage_event_count"],
            "diagnostic_event_count": counts["diagnostic_event_count"],
            "suppressed_event_count": counts["suppressed_event_count"],
            "open_chain_count": counts["open_chain_count"],
            "signal_emitted_count": counts["signal_emitted_count"],
            "terminal_counts": terminal_counts,
            "last_decision_day": _iso(self._last_decision_day),
        }
        digest_value = self._evidence_digest(evidence)
        evidence["event_evidence_sha256"] = digest_value
        evidence["canonical_evidence_sha256"] = digest_value
        return {
            "state_version": "zscore-activity-price-v1",
            "arm": self.params.arm,
            "decision_days": self._decision_days,
            "listing_count": len(self._states),
            "emitted_signal_count": self._emitted_signals,
            "z_entry_count": self._z_entries,
            "z_suppressed_count": self._z_suppressed,
            "ap_suppressed_count": self._ap_suppressed,
            "activity_onset_count": self._activity_onsets,
            "same_day_activity_count": self._same_day_activity,
            "same_day_price_count": self._same_day_price,
            "repeated_activity_count": self._repeated_activity,
            "opposing_price_crossing_count": self._opposing_price_crossings,
            "terminal_counts": terminal_counts,
            "open_chain_count": open_chains,
            "feature_status_counts": status_counts,
            "event_evidence": evidence,
            "last_decision_day": _iso(self._last_decision_day),
            "detector_state_sha256": digest.hexdigest(),
            "restorable": False,
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _jsonable_list(values: Any) -> list[Any]:
    return [_jsonable(dict(item)) if isinstance(item, dict) else _jsonable(item) for item in values]


__all__ = ["ZScoreActivityPriceThesis"]
