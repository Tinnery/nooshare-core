"""Event-level CPO evaluation over immutable StrategyRun evidence.

This module evaluates every Strategy-owned detector/chain event independently
from published Signal Dataset rows. It never writes SignalDataset or Portfolio
facts; the result is an aggregate stored on SignalEvaluationRun.

Design §10.5 is implemented here without inventing accounting semantics:

* the primary uncertainty method is a date-block bootstrap over consecutive
  official trading days (60-day initial block, 40/60/80 sensitivity);
* listing-cluster bootstrap is reported as a secondary sensitivity check;
* each arm comparison uses shared date blocks, fixed seeds and a shared sample
  rule, with paired differences and Holm adjustment on the primary family;
* known-truth coverage simulation uses an independent generator and oracle and
  reports binomial Monte Carlo standard errors. A failed coverage gate is kept
  visible as a limitation instead of being papered over.

Real-history results are research forward returns (``decision_close``, HFQ):
they are not tradable returns or Portfolio PnL, and precision/recall/false
positive rates are never reported for real history.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from nooshare_core.backtest.historical_runtime.clock import DailyClock
from nooshare_core.backtest.historical_runtime.signal_evaluation import (
    STATUS_NO_BAR,
    STATUS_NO_REFERENCE,
    STATUS_NOT_MATURED,
    STATUS_OK,
    _linear_quantile,
    _listing_cluster_bootstrap_mean_ci,
)
from nooshare_core.backtest.historical_runtime.universe import Universe

CPO_EVENT_SCHEMA = "cpo-event-evidence-v1"
EVENT_EVALUATION_SCHEMA = "cpo-event-evaluation-v1"
STATUS_OUT_OF_UNIVERSE = "OUT_OF_UNIVERSE"
STATUS_OUT_OF_COHORT = "OUT_OF_COHORT"
STATUS_WARMUP_WINDOW = "WARMUP_WINDOW"
STATUS_PENDING_OWNER_COHORT_SEMANTICS = "PENDING_OWNER_COHORT_SEMANTICS"
STATUS_PENDING_OWNER_OPEN_CHAIN = "PENDING_OWNER_OPEN_CHAIN"
CPO_PLUGIN = "change-point-onset"
STAGE_PLUGIN = "zscore-activity-price"
STAGE_EVENT_TYPES = ("Z_CANDIDATE", "ACTIVITY_ONSET", "PRICE_CONFIRMATION")
DEFAULT_DATE_BLOCK_LENGTHS = (40, 60, 80)
DEFAULT_PRIMARY_BLOCK_LENGTH = 60
ARM_SIGNAL_STAGE = {
    "Z": "Z_CANDIDATE",
    "ZA": "ACTIVITY_ONSET",
    "ZP": "PRICE_CONFIRMATION",
    "ZAP": "PRICE_CONFIRMATION",
    "AP": "PRICE_CONFIRMATION",
}
PRIMARY_ARM_COMPARISONS = (("ZAP", "Z"), ("ZAP", "ZP"), ("ZAP", "ZA"))
EXPLORATORY_ARM_COMPARISONS = (("ZAP", "AP"), ("Z", "AP"), ("ZA", "AP"))


def _canonical_sha256(value: object) -> str:
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _iso(value: object) -> str | None:
    return None if value is None else str(value)


def _parse_iso_date(value: object, label: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an ISO date string, got {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid ISO date: {value!r}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{label} is not a canonical ISO date: {value!r}")
    return parsed


def _stage_chain_map(event_evidence: Mapping[str, object]) -> dict[str, dict[str, object]]:
    raw = event_evidence.get("events", [])
    if not isinstance(raw, list):
        raise ValueError("Stage event evidence 'events' must be a list")
    result: dict[str, dict[str, object]] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Stage event evidence 'events' contains a non-object")
        chain_id = item.get("chain_id", item.get("event_id"))
        if not isinstance(chain_id, str) or not chain_id:
            raise ValueError("Stage event evidence chain has no chain_id")
        if chain_id in result:
            raise ValueError(f"duplicate stage chain summary {chain_id!r}")
        result[chain_id] = item
    return result


def _normalize_stage_records(
    event_evidence: Mapping[str, object],
) -> tuple[dict[str, object], ...]:
    """Return every event ledger record, preserving category and window flags."""
    raw_records = event_evidence.get("event_records")
    if not isinstance(raw_records, list):
        raise ValueError("Stage event evidence 'event_records' must be a list")
    chains = _stage_chain_map(event_evidence)
    normalized: list[dict[str, object]] = []
    for record in raw_records:
        if not isinstance(record, dict):
            raise ValueError("Stage event evidence contains a non-object record")
        event_id = record.get("event_id")
        event_type = record.get("event_type")
        category = record.get("category")
        listing_id = record.get("listing_id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("Stage event record has no event_id")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError(f"Stage event record {event_id!r} has no event_type")
        if not isinstance(category, str) or not category:
            raise ValueError(f"Stage event record {event_id!r} has no category")
        if not isinstance(listing_id, str) or not listing_id:
            raise ValueError(f"Stage event record {event_id!r} has no listing_id")
        day = _parse_iso_date(record.get("event_date"), f"event {event_id} date")
        chain_id = record.get("chain_id")
        chain = chains.get(str(chain_id)) if chain_id is not None else None
        item: dict[str, object] = {
            "event_id": event_id,
            "event_type": event_type,
            "category": category,
            "chain_id": chain_id,
            "listing_id": listing_id,
            "event_date": day.isoformat(),
            "window": record.get("window"),
            "ledger_index": record.get("ledger_index"),
            "reason": record.get("reason"),
            "details": record.get("details") if isinstance(record.get("details"), dict) else {},
            "arm": record.get("arm", event_evidence.get("arm", "UNKNOWN")),
            "source_status": (
                chain.get("terminal_status", "UNKNOWN")
                if chain is not None
                else record.get("terminal_status", "UNKNOWN")
            ),
            "signal_emitted": record.get("signal_emitted") is True,
            "signal_stage": record.get("signal_stage"),
            "signal_date": record.get("signal_date"),
            "terminal_status": record.get("terminal_status"),
        }
        if category == "stage":
            if record.get("signal_emitted") is True:
                if record.get("signal_stage") != event_type:
                    raise ValueError(
                        f"Stage event {event_id!r} emits a signal without matching signal_stage"
                    )
                if record.get("signal_date") != record.get("event_date"):
                    raise ValueError(
                        f"Stage event {event_id!r} signal_date disagrees with event_date"
                    )
            elif record.get("signal_stage") is not None or record.get("signal_date") is not None:
                raise ValueError(
                    f"Non-emitting stage event {event_id!r} carries signal stage/date metadata"
                )
            item.update(
                {
                    "stage": record.get("stage", event_type),
                    "is_chain_origin": bool(record.get("is_chain_origin", False)),
                    "chain_origin": record.get("chain_origin"),
                    "chain_origin_date": record.get("chain_origin_date"),
                    "z_date": record.get("z_date"),
                    "z_candidate_date": record.get("z_candidate_date"),
                    "activity_date": record.get("activity_date"),
                    "activity_onset_date": record.get("activity_onset_date"),
                    "price_confirmation_date": record.get("price_confirmation_date"),
                    "activity_lag": record.get("activity_lag"),
                    "price_lag": record.get("price_lag"),
                    "opposing_price": bool(record.get("opposing_price", False)),
                }
            )
        normalized.append(item)
    normalized.sort(
        key=lambda item: (
            str(item["event_date"]),
            str(item["listing_id"]),
            str(item["event_id"]),
        )
    )
    return tuple(normalized)


def normalize_strategy_event_rows(
    plugin_id: str, event_evidence: dict[str, object]
) -> tuple[dict[str, object], ...]:
    """Normalize the two accepted Strategy event ledgers without dropping rows.

    For ``change-point-onset`` the legacy ``activity_triggers`` and
    ``candidate_events`` collections are normalized row-for-row.

    For ``zscore-activity-price`` the full ``event_records`` ledger is used when
    present: each stage record is its own event identity and ``signal_emitted``
    is never copied from the parent chain onto stages that did not emit. Older
    fixtures without ``event_records`` still expand ``events`` through the same
    unique emitting-stage mapping so legacy evidence cannot double-count either.
    """
    if event_evidence.get("schema_version") != CPO_EVENT_SCHEMA:
        raise ValueError(
            f"unsupported Strategy event evidence schema {event_evidence.get('schema_version')!r}"
        )
    family = event_evidence.get("strategy_family")
    if family != plugin_id:
        raise ValueError(
            f"Strategy event family {family!r} does not match StrategyRun plugin {plugin_id!r}"
        )

    rows: list[dict[str, object]] = []
    if plugin_id == CPO_PLUGIN:
        for collection, expected_type in (
            ("activity_triggers", "ACTIVITY_TRIGGER"),
            ("candidate_events", "DETECTOR_CANDIDATE"),
        ):
            values = event_evidence.get(collection)
            if not isinstance(values, list):
                raise ValueError(f"CPO event evidence {collection!r} must be a list")
            for item in values:
                if not isinstance(item, dict):
                    raise ValueError(f"CPO event evidence {collection!r} contains a non-object")
                if item.get("event_type") != expected_type:
                    raise ValueError(
                        f"{collection} contains unexpected event_type {item.get('event_type')!r}"
                    )
                rows.append(
                    {
                        "event_id": str(item["event_id"]),
                        "event_type": expected_type,
                        "event_date": str(item["event_date"]),
                        "listing_id": str(item["listing_id"]),
                        "source_status": str(item.get("status", "UNKNOWN")),
                        "selection_status": str(item.get("selection_status", "NOT_APPLICABLE")),
                        "signal_emitted": bool(item.get("signal_emitted", False)),
                        "signal_date": item.get("signal_date"),
                        "arm": str(item.get("arm", event_evidence.get("arm", "UNKNOWN"))),
                    }
                )
    elif plugin_id == STAGE_PLUGIN:
        if isinstance(event_evidence.get("event_records"), list):
            for record in _normalize_stage_records(event_evidence):
                if record["category"] != "stage" or record["event_type"] not in STAGE_EVENT_TYPES:
                    continue
                rows.append(
                    {
                        "event_id": str(record["event_id"]),
                        "source_event_id": record["chain_id"],
                        "chain_id": record["chain_id"],
                        "category": "stage",
                        "stage": record["event_type"],
                        "event_type": str(record["event_type"]),
                        "event_date": str(record["event_date"]),
                        "listing_id": str(record["listing_id"]),
                        "source_status": str(record["source_status"]),
                        "selection_status": "NOT_APPLICABLE",
                        "signal_emitted": bool(record["signal_emitted"]),
                        "signal_stage": record.get("signal_stage"),
                        "signal_date": record.get("signal_date"),
                        "arm": str(record.get("arm", event_evidence.get("arm", "UNKNOWN"))),
                        "window": record.get("window"),
                        "ledger_index": record.get("ledger_index"),
                        "is_chain_origin": bool(record.get("is_chain_origin", False)),
                        "chain_origin": record.get("chain_origin"),
                        "chain_origin_date": record.get("chain_origin_date"),
                        "z_date": record.get("z_date"),
                        "z_candidate_date": record.get("z_candidate_date"),
                        "activity_date": record.get("activity_date"),
                        "activity_onset_date": record.get("activity_onset_date"),
                        "price_confirmation_date": record.get("price_confirmation_date"),
                        "activity_lag": record.get("activity_lag"),
                        "price_lag": record.get("price_lag"),
                        "opposing_price": bool(record.get("opposing_price", False)),
                    }
                )
        else:
            values = event_evidence.get("events")
            if not isinstance(values, list):
                raise ValueError("Stage event evidence 'events' must be a list")
            for item in values:
                if not isinstance(item, dict):
                    raise ValueError("Stage event evidence contains a non-object")
                source_id = str(item["event_id"])
                arm = str(item.get("arm", event_evidence.get("arm", "UNKNOWN")))
                emitted = bool(item.get("signal_emitted", False))
                signal_stage = item.get("signal_stage") or (
                    ARM_SIGNAL_STAGE.get(arm) if emitted else None
                )
                terminal = str(item.get("terminal_status", "UNKNOWN"))
                common = {
                    "source_event_id": source_id,
                    "chain_id": source_id,
                    "category": "stage",
                    "listing_id": str(item["listing_id"]),
                    "source_status": terminal,
                    "selection_status": "NOT_APPLICABLE",
                    "arm": arm,
                    "signal_emitted": emitted,
                    "signal_stage": signal_stage,
                    "signal_date": item.get("signal_date"),
                    "window": item.get("opened_window"),
                }
                for field, event_type in (
                    ("z_date", "Z_CANDIDATE"),
                    ("activity_date", "ACTIVITY_ONSET"),
                    ("price_confirmation_date", "PRICE_CONFIRMATION"),
                ):
                    value = item.get(field)
                    if value is None:
                        continue
                    emits_here = emitted and event_type == signal_stage
                    rows.append(
                        {
                            **common,
                            "event_id": f"{source_id}:{event_type}",
                            "event_type": event_type,
                            "stage": event_type,
                            "event_date": str(value),
                            "signal_emitted": emits_here,
                            "signal_date": (
                                item.get("signal_date")
                                if emits_here
                                else None
                            ),
                        }
                    )
    else:
        raise ValueError(f"unsupported CPO Strategy plugin {plugin_id!r}")

    seen: set[tuple[str, str]] = set()
    normalized: list[dict[str, object]] = []
    for row in rows:
        key = (str(row["event_type"]), str(row["event_id"]))
        if key in seen:
            raise ValueError(f"duplicate Strategy event identity {key!r}")
        seen.add(key)
        try:
            event_day = date.fromisoformat(str(row["event_date"]))
        except ValueError as exc:
            raise ValueError(f"invalid event date for {key!r}") from exc
        row["event_date"] = event_day.isoformat()
        normalized.append(row)
    normalized.sort(
        key=lambda item: (
            str(item["event_type"]),
            str(item["event_date"]),
            str(item["listing_id"]),
            str(item["event_id"]),
        )
    )
    return tuple(normalized)


def strategy_event_dates(
    plugin_id: str, event_evidence: dict[str, object]
) -> tuple[date, ...]:
    return tuple(
        date.fromisoformat(str(item["event_date"]))
        for item in normalize_strategy_event_rows(plugin_id, event_evidence)
    )


def strategy_event_listing_ids(
    plugin_id: str, event_evidence: dict[str, object]
) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                str(item["listing_id"])
                for item in normalize_strategy_event_rows(plugin_id, event_evidence)
            }
        )
    )


_EVENT_Q6 = Decimal("0.000001")


def _event_q6(value: Decimal | float | str | int) -> Decimal:
    """Quantize event-return statistics locally; no portfolio/accounting dependency."""
    numeric = value if isinstance(value, Decimal) else Decimal(str(value))
    return numeric.quantize(_EVENT_Q6, rounding=ROUND_HALF_UP)


def _decimal(value: float | Decimal | str | int | None) -> str | None:
    return None if value is None else format(_event_q6(value), "f")


def _date_block_seed(base_seed: int, horizon: int, block_length: int) -> int:
    """Deterministic seed shared by every arm for a horizon/block size."""
    return base_seed + horizon * 9001 + block_length * 131


def _draw_blocks(
    block_count: int, replicates: int, seed: int
) -> tuple[tuple[int, ...], ...]:
    if block_count <= 0 or replicates <= 0:
        return ()
    rng = random.Random(seed)
    return tuple(
        tuple(rng.randrange(block_count) for _ in range(block_count))
        for _ in range(replicates)
    )


def _block_sums_counts(
    indexed_events: Sequence[tuple[int, float]], block_length: int, day_count: int
) -> tuple[list[float], list[int], int]:
    block_count = (day_count + block_length - 1) // block_length if day_count else 0
    sums = [0.0] * block_count
    counts = [0] * block_count
    for day_index, value in indexed_events:
        if day_index < 0 or day_index >= day_count:
            raise ValueError(f"event day index {day_index} outside [0, {day_count})")
        block = day_index // block_length
        sums[block] += float(value)
        counts[block] += 1
    return sums, counts, block_count


def _date_block_ci_from_indexed(
    indexed_events: Sequence[tuple[int, float]],
    *,
    day_count: int,
    block_length: int,
    replicates: int,
    seed: int,
    draws: tuple[tuple[int, ...], ...] | None = None,
) -> dict[str, object]:
    """Percentile date-block bootstrap CI over consecutive official-day blocks.

    Official trading days are partitioned into consecutive non-overlapping
    blocks of ``block_length`` days (the final block may be shorter). Blocks are
    sampled with replacement; events travel with their block and remain
    event-weighted inside every draw. The same seed/block partition yields the
    same draws for every arm, which is what paired comparisons require.
    """
    sums, counts, block_count = _block_sums_counts(
        indexed_events, block_length, day_count
    )
    if replicates <= 0 or block_count <= 0 or not indexed_events:
        return {
            "block_length": block_length,
            "block_count": block_count,
            "seed": seed,
            "replicates": 0,
            "bootstrap_means_count": 0,
            "mean_ci_lower": None,
            "mean_ci_upper": None,
        }
    block_draws = (
        draws if draws is not None else _draw_blocks(block_count, replicates, seed)
    )
    means: list[float] = []
    for sampled in block_draws:
        total_sum = 0.0
        total_count = 0
        for block_index in sampled:
            total_sum += sums[block_index]
            total_count += counts[block_index]
        if total_count:
            means.append(total_sum / total_count)
    if not means:
        lower = upper = None
    else:
        lower = _linear_quantile(means, 0.025)
        upper = _linear_quantile(means, 0.975)
    return {
        "block_length": block_length,
        "block_count": block_count,
        "seed": seed,
        "replicates": replicates,
        "bootstrap_means_count": len(means),
        "mean_ci_lower": lower,
        "mean_ci_upper": upper,
    }


def _date_block_ci(
    events: Sequence[tuple[date, float]],
    day_index: Mapping[date, int],
    day_count: int,
    *,
    block_length: int,
    replicates: int,
    seed: int,
) -> dict[str, object]:
    indexed: list[tuple[int, float]] = []
    for day, value in events:
        if day not in day_index:
            raise ValueError(f"event date {day} is outside the official calendar")
        indexed.append((day_index[day], value))
    return _date_block_ci_from_indexed(
        indexed,
        day_count=day_count,
        block_length=block_length,
        replicates=replicates,
        seed=seed,
    )


def _holm_adjust(p_values: Sequence[float]) -> list[float]:
    """Holm step-down adjusted p-values, preserving input order."""
    count = len(p_values)
    order = sorted(range(count), key=lambda index: p_values[index])
    adjusted = [0.0] * count
    running = 0.0
    for rank, index in enumerate(order):
        candidate = min(1.0, (count - rank) * float(p_values[index]))
        running = max(running, candidate)
        adjusted[index] = running
    return adjusted


def compare_arms_date_block_bootstrap(
    arm_events: Mapping[str, Sequence[tuple[date, float]]],
    *,
    calendar_days: Sequence[date],
    comparisons: Sequence[tuple[str, str]] = PRIMARY_ARM_COMPARISONS,
    block_lengths: Sequence[int] = DEFAULT_DATE_BLOCK_LENGTHS,
    primary_block_length: int = DEFAULT_PRIMARY_BLOCK_LENGTH,
    replicates: int = 1000,
    seed: int = 42,
) -> dict[str, object]:
    """Paired arm mean differences under shared date blocks and fixed seeds.

    ``arm_events`` maps arm name to its valid ``(event_date, forward_return)``
    observations. Every block size uses one set of block draws shared by all
    arms; the difference for a comparison is computed inside each draw. Holm
    adjustment is applied within the stated comparison family.
    """
    if not block_lengths or any(block <= 0 for block in block_lengths):
        raise ValueError("block_lengths must be positive and non-empty")
    if primary_block_length not in block_lengths:
        raise ValueError("primary_block_length must be one of block_lengths")
    days = sorted(set(calendar_days))
    day_index = {day: index for index, day in enumerate(days)}
    day_count = len(days)
    per_block: list[dict[str, object]] = []
    for block_length in block_lengths:
        block_data: dict[str, tuple[list[float], list[int], int]] = {}
        for arm, events in arm_events.items():
            indexed: list[tuple[int, float]] = []
            for day, value in events:
                if day not in day_index:
                    raise ValueError(
                        f"arm {arm!r} event date {day} is outside the official calendar"
                    )
                indexed.append((day_index[day], float(value)))
            block_data[arm] = _block_sums_counts(indexed, block_length, day_count)
        block_count = max(
            (entry[2] for entry in block_data.values()), default=0
        )
        draw_seed = _date_block_seed(seed, 0, block_length)
        draws = (
            _draw_blocks(block_count, replicates, draw_seed)
            if block_count > 0 and replicates > 0
            else ()
        )
        original_means: dict[str, float | None] = {}
        for arm, events in arm_events.items():
            values = [float(value) for _, value in events]
            original_means[arm] = (sum(values) / len(values)) if values else None
        comparison_items: list[dict[str, object]] = []
        raw_p_values: list[float | None] = []
        for left, right in comparisons:
            left_mean = original_means.get(left)
            right_mean = original_means.get(right)
            point_diff = (
                None
                if left_mean is None or right_mean is None
                else left_mean - right_mean
            )
            diffs: list[float] = []
            if draws and left in block_data and right in block_data:
                left_sums, left_counts, _ = block_data[left]
                right_sums, right_counts, _ = block_data[right]
                for sampled in draws:
                    l_sum = l_count = r_sum = r_count = 0
                    for block_index in sampled:
                        l_sum += left_sums[block_index]
                        l_count += left_counts[block_index]
                        r_sum += right_sums[block_index]
                        r_count += right_counts[block_index]
                    if l_count and r_count:
                        diffs.append(l_sum / l_count - r_sum / r_count)
            if diffs:
                lower = _linear_quantile(diffs, 0.025)
                upper = _linear_quantile(diffs, 0.975)
                n = len(diffs)
                le = sum(1 for value in diffs if value <= 0)
                ge = sum(1 for value in diffs if value >= 0)
                raw_p = min(
                    1.0,
                    2.0
                    * min((le + 1) / (n + 1), (ge + 1) / (n + 1)),
                )
            else:
                lower = upper = raw_p = None
            raw_p_values.append(raw_p)
            comparison_items.append(
                {
                    "left_arm": left,
                    "right_arm": right,
                    "left_mean": _decimal(left_mean),
                    "right_mean": _decimal(right_mean),
                    "mean_difference": _decimal(point_diff),
                    "ci_lower": _decimal(lower),
                    "ci_upper": _decimal(upper),
                    "bootstrap_differences_count": len(diffs),
                    "raw_p_value": None if raw_p is None else float(f"{raw_p:.8f}"),
                }
            )
        if all(p is not None for p in raw_p_values):
            adjusted = _holm_adjust([float(p) for p in raw_p_values if p is not None])
            for item, adjusted_p in zip(comparison_items, adjusted, strict=True):
                item["holm_adjusted_p_value"] = float(f"{adjusted_p:.8f}")
        else:
            for item in comparison_items:
                item["holm_adjusted_p_value"] = None
        per_block.append(
            {
                "block_length": block_length,
                "block_count": block_count,
                "seed": draw_seed,
                "replicates": replicates,
                "paired_differences_within_draw": True,
                "comparisons": comparison_items,
            }
        )
    return {
        "method": "date_block_percentile_paired",
        "primary_block_length": primary_block_length,
        "seed": seed,
        "replicates": replicates,
        "common_date_blocks": True,
        "same_comparison_sample": True,
        "holm_family": [f"{left}-{right}" for left, right in comparisons],
        "block_results": per_block,
    }


def _lag_summary(values: Sequence[int]) -> dict[str, object]:
    ordered = sorted(int(value) for value in values)
    if not ordered:
        return {
            "count": 0,
            "min": None,
            "p10": None,
            "p25": None,
            "median": None,
            "p75": None,
            "p90": None,
            "max": None,
            "mean": None,
        }
    floats = [float(value) for value in ordered]
    return {
        "count": len(ordered),
        "min": ordered[0],
        "p10": _decimal(_linear_quantile(floats, 0.10)),
        "p25": _decimal(_linear_quantile(floats, 0.25)),
        "median": _decimal(_linear_quantile(floats, 0.50)),
        "p75": _decimal(_linear_quantile(floats, 0.75)),
        "p90": _decimal(_linear_quantile(floats, 0.90)),
        "max": ordered[-1],
        "mean": _decimal(sum(ordered) / len(ordered)),
    }


def _stage_funnel_and_diagnostics(
    event_evidence: Mapping[str, object],
    records: Sequence[dict[str, object]],
    stage_rows: Sequence[dict[str, object]],
) -> dict[str, object]:
    chains = list(_stage_chain_map(event_evidence).values())
    category_counts = Counter(str(item["category"]) for item in records)
    type_counts: dict[str, dict[str, int]] = {}
    for item in records:
        category = str(item["category"])
        type_counts.setdefault(category, {})
        event_type = str(item["event_type"])
        type_counts[category][event_type] = type_counts[category].get(event_type, 0) + 1
    for category in type_counts:
        type_counts[category] = dict(sorted(type_counts[category].items()))
    window_counts: dict[str, dict[str, int]] = {}
    for item in records:
        category = str(item["category"])
        window = str(item.get("window", "unspecified"))
        window_counts.setdefault(category, {})
        window_counts[category][window] = window_counts[category].get(window, 0) + 1
    for category in window_counts:
        window_counts[category] = dict(sorted(window_counts[category].items()))
    terminal_counts: Counter[str] = Counter()
    for chain in chains:
        terminal_counts[str(chain.get("terminal_status", "UNKNOWN"))] += 1
    zcandidate_count = sum(1 for chain in chains if chain.get("z_date") is not None)
    activity_confirmed_count = sum(
        1 for chain in chains if chain.get("activity_date") is not None
    )
    price_confirmed_count = sum(
        1 for chain in chains if chain.get("price_confirmation_date") is not None
    )
    signal_emitted_count = sum(
        1 for chain in chains if bool(chain.get("signal_emitted", False))
    )
    open_chain_count = sum(
        1 for chain in chains if bool(chain.get("open_at_run_end", False))
    )
    crossed_boundary_count = sum(
        1 for chain in chains if bool(chain.get("crossed_published_boundary", False))
    )
    activity_lags = [
        int(row["activity_lag"])
        for row in stage_rows
        if row.get("activity_lag") is not None
    ]
    price_lags = [
        int(row["price_lag"])
        for row in stage_rows
        if row.get("price_lag") is not None
    ]
    episodes: dict[tuple[str, int], dict[str, int]] = defaultdict(
        lambda: {"trigger_count": 0, "terminal_count": 0, "signal_count": 0}
    )
    for chain in chains:
        listing = str(chain.get("listing_id"))
        origin_day_raw = chain.get("event_date") or chain.get("z_date") or chain.get(
            "activity_date"
        )
        if origin_day_raw:
            origin_day = date.fromisoformat(str(origin_day_raw))
            episodes[(listing, origin_day.year)]["trigger_count"] += 1
        terminal_day_raw = chain.get("terminal_date")
        if terminal_day_raw:
            terminal_day = date.fromisoformat(str(terminal_day_raw))
            episodes[(listing, terminal_day.year)]["terminal_count"] += 1
        signal_day_raw = chain.get("signal_date")
        if signal_day_raw:
            signal_day = date.fromisoformat(str(signal_day_raw))
            episodes[(listing, signal_day.year)]["signal_count"] += 1
    listing_year_rows = [
        {
            "listing_id": listing,
            "year": year,
            **counts,
        }
        for (listing, year), counts in sorted(episodes.items())
    ]
    total_chains = len(chains)
    diagnostics = type_counts.get("diagnostic", {})
    suppressed = type_counts.get("suppressed", {})
    same_day_activity = diagnostics.get("SAME_DAY_ACTIVITY_CROSSING", 0)
    same_day_price = diagnostics.get("SAME_DAY_PRICE_CROSSING", 0)
    opposing_events = terminal_counts.get("OPPOSING_PRICE_EVENT", 0)
    timeout_events = terminal_counts.get("ACTIVITY_TIMEOUT", 0) + terminal_counts.get(
        "PRICE_TIMEOUT", 0
    )
    return {
        "chain_count": total_chains,
        "zcandidate_count": zcandidate_count,
        "activity_confirmed_count": activity_confirmed_count,
        "price_confirmed_count": price_confirmed_count,
        "signal_emitted_count": signal_emitted_count,
        "terminal_status_counts": dict(sorted(terminal_counts.items())),
        "open_chain_count": open_chain_count,
        "crossed_published_boundary_count": crossed_boundary_count,
        "stage_event_counts": {
            stage: sum(1 for row in stage_rows if row["event_type"] == stage)
            for stage in STAGE_EVENT_TYPES
        },
        "stage_event_counts_total": len(stage_rows),
        "funnel_ratio_denominators": {
            "activity_confirmed_over_zcandidate": "zcandidate_count",
            "price_confirmed_over_activity_confirmed": "activity_confirmed_count",
            "price_confirmed_over_zcandidate": "zcandidate_count",
            "signal_emitted_over_zcandidate": "zcandidate_count",
        },
        "funnel_ratios": {
            "activity_confirmed_over_zcandidate": (
                None
                if zcandidate_count == 0
                else _decimal(activity_confirmed_count / zcandidate_count)
            ),
            "price_confirmed_over_activity_confirmed": (
                None
                if activity_confirmed_count == 0
                else _decimal(price_confirmed_count / activity_confirmed_count)
            ),
            "price_confirmed_over_zcandidate": (
                None
                if zcandidate_count == 0
                else _decimal(price_confirmed_count / zcandidate_count)
            ),
            "signal_emitted_over_zcandidate": (
                None
                if zcandidate_count == 0
                else _decimal(signal_emitted_count / zcandidate_count)
            ),
            "same_day_activity_over_chains": (
                None
                if total_chains == 0
                else _decimal(same_day_activity / total_chains)
            ),
            "same_day_price_over_chains": (
                None
                if total_chains == 0
                else _decimal(same_day_price / total_chains)
            ),
            "opposing_over_chains": (
                None
                if total_chains == 0
                else _decimal(opposing_events / total_chains)
            ),
            "timeout_over_chains": (
                None
                if total_chains == 0
                else _decimal(timeout_events / total_chains)
            ),
        },
        "lag_distributions": {
            "activity_lag": _lag_summary(activity_lags),
            "price_lag": _lag_summary(price_lags),
        },
        "same_day_diagnostic_counts": {
            "SAME_DAY_ACTIVITY_CROSSING": same_day_activity,
            "SAME_DAY_PRICE_CROSSING": same_day_price,
        },
        "listing_year_episodes": listing_year_rows,
        "record_category_counts": dict(sorted(category_counts.items())),
        "record_type_counts": type_counts,
        "record_window_counts": dict(sorted(window_counts.items())),
        "diagnostic_event_type_counts": diagnostics,
        "suppressed_event_type_counts": suppressed,
        "refractory_behavior_note": (
            "Constants are Strategy-owned; this evaluator reports the frozen "
            "records without changing thresholds, windows, or terminal states."
        ),
    }


def _empty_lag_summary() -> dict[str, object]:
    return _lag_summary(())


def _coverage_seed(
    base_seed: int, namespace: str, replicate: int, scenario: str
) -> int:
    payload = f"{namespace}:{scenario}:{base_seed}:{replicate}".encode()
    return int(hashlib.sha256(payload).hexdigest()[:16], 16)


def _generate_coverage_events(
    scenario: str, *, replicate: int, base_seed: int, day_count: int
) -> tuple[list[tuple[int, float]], float]:
    """Independent synthetic event generator with a known true mean.

    Chain episodes span the accepted 40-day stage window and the forward
    return observes 20 trading days after the event date, so effective date
    dependence can reach about 60 official trading days. The generator uses a
    namespace distinct from the estimator's bootstrap seed stream.
    """
    if scenario not in (
        "short_memory",
        "chain_horizon_memory",
        "long_memory",
    ):
        raise ValueError(f"unknown coverage simulation scenario {scenario!r}")
    rng = random.Random(
        _coverage_seed(base_seed, "generator_independent", replicate, scenario)
    )
    true_mean = 0.01
    if scenario == "short_memory":
        event_days = sorted(
            rng.randrange(0, day_count - 20) for _ in range(48)
        )
        events = [
            (day, rng.gauss(0.0, 0.05) + true_mean)
            for day in event_days
        ]
        return events, true_mean

    if scenario == "chain_horizon_memory":
        noise_sigma = 0.08
        phi = 0.90
        episode_shock_sigma = 0.04
    else:  # long_memory
        noise_sigma = 0.10
        phi = 0.985
        episode_shock_sigma = 0.05

    latent: list[float] = []
    innovation_scale = noise_sigma * math.sqrt(1.0 - phi * phi)
    latent.append(rng.gauss(0.0, noise_sigma))
    for _ in range(1, day_count):
        latent.append(phi * latent[-1] + rng.gauss(0.0, innovation_scale))

    events: list[tuple[int, float]] = []
    # 12 chain episodes; each episode has earlier/later stage dates within a
    # 40-day chain window. The shared episode shock plus overlapping 20-day
    # forward windows creates realistic temporal dependence.
    for _episode in range(12):
        start = rng.randrange(0, day_count - 60)
        shock = rng.gauss(0.0, episode_shock_sigma)
        offsets = sorted(rng.randrange(0, 40) for _ in range(4))
        for offset in offsets:
            event_day = start + offset
            forward_window_mean = sum(
                latent[event_day : min(day_count, event_day + 20)]
            ) / 20.0
            value = (
                true_mean
                + shock
                + forward_window_mean
                + rng.gauss(0.0, 0.02)
            )
            events.append((event_day, value))
    return events, true_mean


def run_known_truth_coverage_simulation(
    *,
    replicates: int = 400,
    block_lengths: Sequence[int] = DEFAULT_DATE_BLOCK_LENGTHS,
    bootstrap_replicates: int = 200,
    seed: int = 20261224,
    scenarios: Sequence[str] = (
        "short_memory",
        "chain_horizon_memory",
        "long_memory",
    ),
) -> dict[str, object]:
    """Known-truth empirical coverage simulation for the date-block CI.

    Each scenario/block configuration runs at least 400 simulated datasets unless
    the caller explicitly requests a different validation size; the returned
    gate is based on the actual empirical coverage and its binomial Monte Carlo
    standard error. Estimator bootstrap seeds are derived in a separate
    namespace from the data generator seeds.
    """
    if replicates < 400:
        raise ValueError(
            "known-truth coverage simulation requires at least 400 replicates per configuration"
        )
    if any(block <= 0 for block in block_lengths):
        raise ValueError("block_lengths must be positive")
    if not scenarios or any(
        scenario not in ("short_memory", "chain_horizon_memory", "long_memory")
        for scenario in scenarios
    ):
        raise ValueError("scenarios must contain known coverage simulation scenarios")
    day_count = 480
    nominal = 0.95
    scenario_results: dict[str, object] = {}
    failed: list[str] = []
    for scenario in scenarios:
        block_results: dict[str, object] = {}
        for block_length in block_lengths:
            covered = 0
            finished = 0
            for replicate in range(replicates):
                events, true_mean = _generate_coverage_events(
                    scenario,
                    replicate=replicate,
                    base_seed=seed,
                    day_count=day_count,
                )
                estimator_seed = _coverage_seed(
                    seed, "estimator_independent", replicate, scenario
                )
                ci = _date_block_ci_from_indexed(
                    events,
                    day_count=day_count,
                    block_length=block_length,
                    replicates=bootstrap_replicates,
                    seed=estimator_seed + block_length,
                )
                lower = ci["mean_ci_lower"]
                upper = ci["mean_ci_upper"]
                finished += 1
                if (
                    lower is not None
                    and upper is not None
                    and float(lower) <= true_mean <= float(upper)
                ):
                    covered += 1
            coverage = covered / finished if finished else 0.0
            mcse = (
                math.sqrt(coverage * (1.0 - coverage) / finished)
                if finished
                else 0.0
            )
            # The coverage gate is strict: empirical coverage must reach the
            # nominal 95% level. The two-MCSE tolerance band is reported as
            # descriptive information only, never used to relabel a failure.
            lower_bound = coverage - 1.96 * mcse
            meets_nominal = coverage >= nominal
            within_tolerance = coverage >= nominal - 1.96 * mcse
            key = str(block_length)
            block_results[key] = {
                "block_length": block_length,
                "replicates": finished,
                "covered": covered,
                "coverage": round(coverage, 6),
                "mcse": round(mcse, 6),
                "nominal_coverage": nominal,
                "coverage_lower_95": round(lower_bound, 6),
                "meets_nominal_coverage": bool(meets_nominal),
                "within_two_mcse_tolerance": bool(within_tolerance),
            }
            if not meets_nominal:
                failed.append(f"{scenario}:{block_length}")
        scenario_results[scenario] = {
            "description": (
                "Independent event returns"
                if scenario == "short_memory"
                else (
                    "40-day chain episode + 20-day forward horizon dependence"
                    if scenario == "chain_horizon_memory"
                    else "Persistent long-memory factor with chain episodes"
                )
            ),
            "block_results": block_results,
        }
    return {
        "schema_version": "cpo-date-block-coverage-v1",
        "method": {
            "estimator": "date_block_percentile_bootstrap",
            "generator": "independent_known_truth_chain_event_generator",
            "generator_seed_namespace": "generator_independent",
            "estimator_seed_namespace": "estimator_independent",
            "oracle": "true_mean_membership_check_independent_of_estimator",
            "known_true_mean": 0.01,
            "dependence_horizon_days": 60,
            "calendar_days_per_replicate": day_count,
            "bootstrap_replicates": bootstrap_replicates,
            "seed": seed,
            "nominal_coverage": nominal,
            "minimum_replicates_per_configuration": 400,
        },
        "replicates_per_configuration": replicates,
        "scenarios": scenario_results,
        "gate": {
            "criterion": (
                "empirical coverage >= nominal 95% for every scenario/block "
                "configuration (two-MCSE band is descriptive only)"
            ),
            "passed": not failed,
            "failed_configurations": failed,
            "note": (
                "A failed configuration is reported as a limitation of the "
                "uncertainty method; it is never silently upgraded to PASS."
            ),
        },
    }


def _evaluate_observations_horizon(
    observations: Sequence[dict[str, object]],
    *,
    horizon: int,
    research_clock: DailyClock,
    day_index: Mapping[date, int],
    days: Sequence[date],
    listing_allowed: Callable[[str, date], bool],
    cohort_start_date: date | None,
    cohort_end_date: date | None,
    bootstrap_replicates: int,
    bootstrap_seed: int,
    block_lengths: Sequence[int],
    primary_block_length: int,
) -> tuple[dict[str, object], list[tuple[date, float]]]:
    returns: list[float] = []
    valid_events: list[tuple[date, float]] = []
    returns_by_listing: dict[str, list[float]] = defaultdict(list)
    observation_status_counts: Counter[str] = Counter()
    pending_reason_counts: Counter[str] = Counter()
    window_counts: Counter[str] = Counter()
    source_counts = Counter(str(item.get("source_status", "UNKNOWN")) for item in observations)
    selection_counts = Counter(
        str(item.get("selection_status", "NOT_APPLICABLE")) for item in observations
    )
    for item in observations:
        listing_id = str(item["listing_id"])
        event_day = date.fromisoformat(str(item["event_date"]))
        pending_reasons = tuple(str(reason) for reason in item.get("pending_owner_reasons", ()))
        for reason in pending_reasons:
            pending_reason_counts[reason] += 1
        window = item.get("window")
        if isinstance(window, str):
            window_counts[window] += 1
        else:
            window_counts["unspecified"] += 1
        status: str
        forward_return: float | None = None
        if (
            (cohort_start_date is not None and event_day < cohort_start_date)
            or (cohort_end_date is not None and event_day > cohort_end_date)
        ):
            status = STATUS_OUT_OF_COHORT
        elif window == "warmup":
            status = STATUS_WARMUP_WINDOW
        elif "warmup_candidate_to_published_window" in pending_reasons:
            status = STATUS_PENDING_OWNER_COHORT_SEMANTICS
        elif "run_end_open_chain_censoring" in pending_reasons:
            status = STATUS_PENDING_OWNER_OPEN_CHAIN
        elif not listing_allowed(listing_id, event_day):
            status = STATUS_OUT_OF_UNIVERSE
        elif event_day not in day_index:
            raise ValueError(
                f"event {item.get('event_id')!r} date {event_day} is not in the official calendar"
            )
        else:
            reference_bar = research_clock.bar_store.get_bar(listing_id, event_day)
            if reference_bar is None or reference_bar.close is None:
                status = STATUS_NO_REFERENCE
            else:
                reference_index = day_index[event_day]
                target_index = reference_index + horizon
                if target_index >= len(days):
                    status = STATUS_NOT_MATURED
                else:
                    observation_day = days[target_index]
                    observation_bar = research_clock.bar_store.get_bar(
                        listing_id, observation_day
                    )
                    if observation_bar is None or observation_bar.close is None:
                        status = STATUS_NO_BAR
                    else:
                        value = _event_q6(
                            _event_q6(observation_bar.close)
                            / _event_q6(reference_bar.close)
                            - Decimal(1)
                        )
                        status = STATUS_OK
                        forward_return = float(value)
                        returns.append(forward_return)
                        valid_events.append((event_day, forward_return))
                        returns_by_listing[listing_id].append(forward_return)
        observation_status_counts[status] += 1

    sample_count = len(returns)
    event_count = len(observations)
    mean_value = (sum(returns) / sample_count) if sample_count else None
    median_value = _linear_quantile(returns, 0.5) if returns else None
    ci_low, ci_high, cluster_count = _listing_cluster_bootstrap_mean_ci(
        dict(returns_by_listing),
        replicates=bootstrap_replicates,
        seed=bootstrap_seed + horizon,
    )
    block_results: list[dict[str, object]] = []
    primary_block: dict[str, object] | None = None
    for block_length in block_lengths:
        seed = _date_block_seed(bootstrap_seed, horizon, block_length)
        block_ci = _date_block_ci(
            valid_events,
            day_index,
            len(days),
            block_length=block_length,
            replicates=bootstrap_replicates,
            seed=seed,
        )
        item = {
            **block_ci,
            "mean_ci_lower": _decimal(block_ci["mean_ci_lower"]),
            "mean_ci_upper": _decimal(block_ci["mean_ci_upper"]),
            "replicates": bootstrap_replicates if valid_events else 0,
        }
        block_results.append(item)
        if block_length == primary_block_length:
            primary_block = item
    if primary_block is None:
        primary_block = block_results[0] if block_results else {
            "block_length": primary_block_length,
            "block_count": 0,
            "seed": _date_block_seed(bootstrap_seed, horizon, primary_block_length),
            "replicates": 0,
            "mean_ci_lower": None,
            "mean_ci_upper": None,
        }
    summary: dict[str, object] = {
        "horizon_days": horizon,
        "event_count": event_count,
        "sample_count": sample_count,
        "excluded_count": event_count - sample_count,
        "source_status_counts": dict(sorted(source_counts.items())),
        "selection_status_counts": dict(sorted(selection_counts.items())),
        "signal_emitted_count": sum(
            1 for item in observations if bool(item.get("signal_emitted", False))
        ),
        "observation_status_counts": dict(sorted(observation_status_counts.items())),
        "pending_owner_semantics_counts": dict(sorted(pending_reason_counts.items())),
        "window_counts": dict(sorted(window_counts.items())),
        "mean_return": _decimal(mean_value),
        "median_return": _decimal(median_value),
        "p10_return": _decimal(_linear_quantile(returns, 0.10) if returns else None),
        "p25_return": _decimal(_linear_quantile(returns, 0.25) if returns else None),
        "p75_return": _decimal(_linear_quantile(returns, 0.75) if returns else None),
        "p90_return": _decimal(_linear_quantile(returns, 0.90) if returns else None),
        "min_return": _decimal(min(returns) if returns else None),
        "max_return": _decimal(max(returns) if returns else None),
        "win_rate": _decimal(
            sum(1 for value in returns if value > 0) / sample_count
            if sample_count
            else None
        ),
        "bootstrap_method": "date_block_percentile",
        "bootstrap_block_length": primary_block_length,
        "bootstrap_seed": bootstrap_seed,
        "bootstrap_replicates": bootstrap_replicates if valid_events else 0,
        "bootstrap_block_count": primary_block.get("block_count", 0),
        "mean_ci_lower": primary_block.get("mean_ci_lower"),
        "mean_ci_upper": primary_block.get("mean_ci_upper"),
        # Backward-compatible listing-cluster keys are preserved explicitly as
        # the secondary sensitivity method, not confused with the primary CI.
        "bootstrap_cluster_count": cluster_count,
        "listing_cluster_bootstrap": {
            "method": "listing_cluster_percentile",
            "cluster_count": cluster_count,
            "replicates": bootstrap_replicates if cluster_count >= 2 else 0,
            "seed": bootstrap_seed + horizon,
            "mean_ci_lower": _decimal(ci_low),
            "mean_ci_upper": _decimal(ci_high),
        },
        "date_block_bootstrap": {
            "method": "non_overlapping_date_block_percentile",
            "primary_block_length": primary_block_length,
            "seed_derivation": "base_seed + horizon * 9001 + block_length * 131",
            "sensitivity": block_results,
        },
    }
    return summary, valid_events


def evaluate_strategy_event_evidence(
    *,
    strategy_run_id: str,
    plugin_id: str,
    plugin_version: str,
    event_evidence: dict[str, object],
    strategy_input_fingerprints: list[dict[str, object]],
    research_clock: DailyClock,
    universe: Universe,
    horizons: tuple[int, ...],
    cohort_start_date: date | None = None,
    cohort_end_date: date | None = None,
    bootstrap_replicates: int = 1000,
    bootstrap_seed: int = 42,
    event_universe_contains: Callable[[str, date], bool] | None = None,
    date_block_lengths: Sequence[int] = DEFAULT_DATE_BLOCK_LENGTHS,
    primary_block_length: int = DEFAULT_PRIMARY_BLOCK_LENGTH,
) -> dict[str, object]:
    """Evaluate every frozen event against official-session HFQ forward returns.

    Every event produces exactly one observation status per requested horizon.
    The denominator is the complete event population: out-of-universe,
    out-of-cohort, warmup and Owner-pending observations remain in the
    denominator as explicit exclusions and never receive a fabricated return.
    """
    if not horizons or any(horizon <= 0 for horizon in horizons):
        raise ValueError("event evaluation horizons must be positive and non-empty")
    if not date_block_lengths or any(item <= 0 for item in date_block_lengths):
        raise ValueError("date_block_lengths must be positive and non-empty")
    if primary_block_length not in date_block_lengths:
        raise ValueError("primary_block_length must be in date_block_lengths")
    if bootstrap_replicates < 0:
        raise ValueError("bootstrap_replicates must be non-negative")

    source_digest = _canonical_sha256(event_evidence)
    days = research_clock.calendar.trading_days
    day_index = {day: index for index, day in enumerate(days)}
    if not days and normalize_strategy_event_rows(plugin_id, event_evidence):
        raise ValueError("CPO event evaluation requires an official trading calendar")

    def _allowed(listing: str, event_day: date) -> bool:
        if event_universe_contains is not None:
            return bool(event_universe_contains(listing, event_day))
        return listing in universe

    stage_rows = normalize_strategy_event_rows(plugin_id, event_evidence)
    if plugin_id == STAGE_PLUGIN:
        full_records: tuple[dict[str, object], ...] = ()
        stage_observations: list[dict[str, object]] = []
        signal_observations: list[dict[str, object]] = []
        funnel: dict[str, object] = {}
        if isinstance(event_evidence.get("event_records"), list):
            full_records = _normalize_stage_records(event_evidence)
            chains = _stage_chain_map(event_evidence)
            raw_published_start = event_evidence.get("published_window_start_date")
            if raw_published_start is None:
                raise ValueError(
                    "Stage event evidence has no published_window_start_date boundary"
                )
            published_start = _parse_iso_date(
                raw_published_start, "published_window_start_date"
            )
            chain_meta: dict[str, dict[str, object]] = {}
            for chain_id, chain in chains.items():
                chain_meta[chain_id] = {
                    "origin_window": chain.get("opened_window"),
                    "open_at_run_end": bool(chain.get("open_at_run_end", False)),
                    "crossed_boundary": bool(
                        chain.get("crossed_published_boundary", False)
                    ),
                    "terminal_status": chain.get("terminal_status", "UNKNOWN"),
                    "signal_emitted": bool(chain.get("signal_emitted", False)),
                }
            records_by_chain: dict[str, list[dict[str, object]]] = defaultdict(list)
            for record in full_records:
                chain_id = record.get("chain_id")
                if isinstance(chain_id, str):
                    records_by_chain[chain_id].append(record)
            for row in stage_rows:
                chain_id = str(row.get("chain_id") or row.get("source_event_id") or "")
                meta = chain_meta.get(chain_id, {})
                window = row.get("window")
                event_day = date.fromisoformat(str(row["event_date"]))
                if window not in ("warmup", "published"):
                    window = "published" if event_day >= published_start else "warmup"
                origin_window = meta.get("origin_window")
                if origin_window is None:
                    origin_records = [
                        item
                        for item in records_by_chain.get(chain_id, [])
                        if item.get("category") == "stage"
                        and bool(item.get("is_chain_origin", False))
                    ]
                    if origin_records:
                        origin_window = origin_records[0].get("window")
                crossed_boundary = bool(meta.get("crossed_boundary", False)) or (
                    origin_window == "warmup" and window == "published"
                )
                pending_reasons: list[str] = []
                if (
                    origin_window == "warmup"
                    and window == "published"
                ) or (crossed_boundary and window == "published"):
                    pending_reasons.append("warmup_candidate_to_published_window")
                if bool(meta.get("open_at_run_end", False)):
                    pending_reasons.append("run_end_open_chain_censoring")
                observation = {
                    **row,
                    "source_status": str(
                        meta.get("terminal_status", row.get("source_status", "UNKNOWN"))
                    ),
                    "window": window,
                    "chain_origin_window": origin_window,
                    "crossed_published_boundary": crossed_boundary,
                    "open_at_run_end": bool(meta.get("open_at_run_end", False)),
                    "pending_owner_reasons": pending_reasons,
                }
                stage_observations.append(observation)
                if bool(row.get("signal_emitted", False)):
                    signal_observations.append(
                        {
                            **observation,
                            "event_type": "SIGNAL_EMITTED",
                            "signal_stage": row.get("signal_stage"),
                            "source_event_id": row.get("event_id"),
                        }
                    )
            stage_observations.sort(
                key=lambda item: (
                    str(item["event_type"]),
                    str(item["event_date"]),
                    str(item["listing_id"]),
                    str(item["event_id"]),
                )
            )
            signal_observations.sort(
                key=lambda item: (
                    str(item["event_date"]),
                    str(item["listing_id"]),
                    str(item["event_id"]),
                )
            )
            funnel = _stage_funnel_and_diagnostics(
                event_evidence, full_records, stage_rows
            )
            pending_owner_chains = []
            for chain_id, chain in sorted(chains.items()):
                origin_window = chain.get("opened_window")
                out_of_window = (
                    origin_window == "warmup"
                    and chain.get("terminal_window") == "published"
                ) or bool(chain.get("crossed_published_boundary", False))
                if bool(chain.get("open_at_run_end", False)) or out_of_window:
                    pending_owner_chains.append(
                        {
                            "chain_id": chain_id,
                            "listing_id": chain.get("listing_id"),
                            "opened_window": origin_window,
                            "terminal_window": chain.get("terminal_window"),
                            "terminal_status": chain.get("terminal_status"),
                            "open_at_run_end": bool(
                                chain.get("open_at_run_end", False)
                            ),
                            "crossed_published_boundary": bool(
                                chain.get("crossed_published_boundary", False)
                            ),
                            "z_date": chain.get("z_date"),
                            "activity_date": chain.get("activity_date"),
                            "price_confirmation_date": chain.get(
                                "price_confirmation_date"
                            ),
                            "signal_emitted": bool(
                                chain.get("signal_emitted", False)
                            ),
                        }
                    )
            funnel["pending_owner_semantics"] = {
                "chains": pending_owner_chains,
                "chain_count": len(pending_owner_chains),
                "pause_scope": (
                    "statistical inclusion of warmup-candidate/published-confirmation "
                    "chains and run-end open chains; raw states/flags preserved"
                ),
                "minimal_owner_question": (
                    "Design §10.3 does not uniquely define run-end open-chain "
                    "censoring or warmup-candidate-to-published-window cohort "
                    "membership; should these chains be included in, excluded "
                    "from, or separately censored in the primary denominator?"
                ),
            }
        else:
            for row in stage_rows:
                event_day = date.fromisoformat(str(row["event_date"]))
                window = row.get("window")
                if window not in ("warmup", "published"):
                    raw_start = event_evidence.get("published_window_start_date")
                    if isinstance(raw_start, str):
                        try:
                            published_start = date.fromisoformat(raw_start)
                            window = (
                                "published" if event_day >= published_start else "warmup"
                            )
                        except ValueError:
                            window = "unspecified"
                    else:
                        window = "unspecified"
                observation = {
                    **row,
                    "window": window,
                    "pending_owner_reasons": [],
                }
                stage_observations.append(observation)
                if bool(row.get("signal_emitted", False)):
                    signal_observations.append(
                        {**observation, "event_type": "SIGNAL_EMITTED"}
                    )
            funnel = _stage_funnel_and_diagnostics(
                event_evidence, (), stage_rows
            )
            funnel["pending_owner_semantics"] = {
                "chains": [],
                "chain_count": 0,
                "pause_scope": "legacy fixture without event_records",
                "minimal_owner_question": None,
            }
        groups: dict[str, list[dict[str, object]]] = defaultdict(list)
        for item in stage_observations:
            groups[str(item["event_type"])].append(item)
        if signal_observations:
            groups["SIGNAL_EMITTED"] = signal_observations
        observations_by_type = dict(sorted(groups.items()))
        top_event_rows = stage_observations
        stage_result_extra: dict[str, object] = {
            "chain_count": funnel.get("chain_count", 0),
            "signal_emitted_count": funnel.get("signal_emitted_count", 0),
            "stage_funnel": funnel,
        }
    else:
        legacy_rows = [
            {
                **row,
                "window": "unspecified",
                "pending_owner_reasons": [],
            }
            for row in stage_rows
        ]
        groups = defaultdict(list)
        for item in legacy_rows:
            groups[str(item["event_type"])].append(item)
        observations_by_type = dict(sorted(groups.items()))
        top_event_rows = legacy_rows
        stage_result_extra = {}

    horizon_summaries: list[dict[str, object]] = []
    for event_type in sorted(observations_by_type):
        observations = observations_by_type[event_type]
        for horizon in sorted(horizons):
            summary, _ = _evaluate_observations_horizon(
                observations,
                horizon=horizon,
                research_clock=research_clock,
                day_index=day_index,
                days=days,
                listing_allowed=_allowed,
                cohort_start_date=cohort_start_date,
                cohort_end_date=cohort_end_date,
                bootstrap_replicates=bootstrap_replicates,
                bootstrap_seed=bootstrap_seed,
                block_lengths=date_block_lengths,
                primary_block_length=primary_block_length,
            )
            summary["event_type"] = event_type
            horizon_summaries.append(summary)

    event_type_counts = Counter(
        str(item["event_type"]) for item in top_event_rows
    )
    result: dict[str, object] = {
        "schema_version": EVENT_EVALUATION_SCHEMA,
        "source": {
            "strategy_run_id": strategy_run_id,
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "event_evidence_schema_version": event_evidence.get("schema_version"),
            "event_evidence_sha256": source_digest,
            "strategy_input_fingerprints": strategy_input_fingerprints,
        },
        "event_count": len(top_event_rows),
        "event_type_counts": dict(sorted(event_type_counts.items())),
        "source_status_counts": {
            event_type: dict(
                sorted(
                    Counter(
                        str(item.get("source_status", "UNKNOWN"))
                        for item in observations
                    ).items()
                )
            )
            for event_type, observations in sorted(observations_by_type.items())
        },
        "selection_status_counts": {
            event_type: dict(
                sorted(
                    Counter(
                        str(item.get("selection_status", "NOT_APPLICABLE"))
                        for item in observations
                    ).items()
                )
            )
            for event_type, observations in sorted(observations_by_type.items())
        },
        "horizon_summaries": horizon_summaries,
        "statistics_method": {
            "primary_method": "date_block_bootstrap",
            "primary_block_length": primary_block_length,
            "block_lengths": list(date_block_lengths),
            "secondary_method": "listing_cluster_bootstrap",
            "bootstrap_replicates": bootstrap_replicates,
            "bootstrap_seed": bootstrap_seed,
            "price_convention": "hfq_research",
            "reference_basis": "decision_close",
            "primary_horizon_days": 20,
            "secondary_horizons_days": [1, 5, 10],
            "research_forward_returns_only": True,
            "accounting_or_pnl_semantics": False,
            "truth_based_detector_metrics": "not_applicable_real_history",
            "paired_comparison_plan": {
                "primary_comparisons": [
                    [left, right] for left, right in PRIMARY_ARM_COMPARISONS
                ],
                "exploratory_comparisons": [
                    [left, right] for left, right in EXPLORATORY_ARM_COMPARISONS
                ],
                "common_date_blocks": True,
                "fixed_seeds": True,
                "paired_difference_within_draw": True,
                "holm_family": "primary comparisons",
            },
            "coverage_simulation_required": True,
        },
        **stage_result_extra,
    }
    return result


__all__ = [
    "ARM_SIGNAL_STAGE",
    "DEFAULT_DATE_BLOCK_LENGTHS",
    "DEFAULT_PRIMARY_BLOCK_LENGTH",
    "EVENT_EVALUATION_SCHEMA",
    "EXPLORATORY_ARM_COMPARISONS",
    "PRIMARY_ARM_COMPARISONS",
    "STATUS_OUT_OF_COHORT",
    "STATUS_OUT_OF_UNIVERSE",
    "STATUS_PENDING_OWNER_COHORT_SEMANTICS",
    "STATUS_PENDING_OWNER_OPEN_CHAIN",
    "STATUS_WARMUP_WINDOW",
    "compare_arms_date_block_bootstrap",
    "evaluate_strategy_event_evidence",
    "normalize_strategy_event_rows",
    "run_known_truth_coverage_simulation",
    "strategy_event_dates",
    "strategy_event_listing_ids",
]
