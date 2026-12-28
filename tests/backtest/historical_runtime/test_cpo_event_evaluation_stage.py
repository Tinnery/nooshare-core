"""CPO stage-event evaluation, universe, denominator and statistical tests."""

from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.cpo_event_evaluation import (
    STATUS_NO_BAR,
    STATUS_NOT_MATURED,
    STATUS_OK,
    STATUS_OUT_OF_COHORT,
    STATUS_OUT_OF_UNIVERSE,
    STATUS_PENDING_OWNER_COHORT_SEMANTICS,
    STATUS_PENDING_OWNER_OPEN_CHAIN,
    STATUS_WARMUP_WINDOW,
    _date_block_ci_from_indexed,
    compare_arms_date_block_bootstrap,
    evaluate_strategy_event_evidence,
    normalize_strategy_event_rows,
    run_known_truth_coverage_simulation,
)
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.trusted_clock_factory import seal_test_clock

A = "00000000-0000-0000-0000-000000000001"
B = "00000000-0000-0000-0000-000000000002"
DAYS = [date(2024, 1, 2) + timedelta(days=i) for i in range(60)]
# The date sequence is a synthetic official calendar; using all days keeps
# hand-computed offsets trivial without touching real market facts.


def _clock(*, missing: set[date] | None = None) -> DailyClock:
    missing = missing or set()
    bars: list[Bar] = []
    for index, day in enumerate(DAYS):
        if day in missing:
            continue
        close_a = Decimal(10 + index)
        close_b = Decimal(20 + index)
        for listing, close in ((A, close_a), (B, close_b)):
            bars.append(
                Bar(
                    listing_id=listing,
                    trade_date=day,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1000,
                )
            )
    return seal_test_clock(
        DailyClock(
            calendar=TradingCalendar(list(DAYS)),
            bar_store=DailyBarStore(bars),
            source_product=SOURCE_HFQ,
            calendar_source="official",
        ),
        source_product=SOURCE_HFQ,
        calendar_source="official",
    )


def _record(
    *,
    event_id: str,
    event_type: str,
    category: str,
    chain_id: str | None,
    listing_id: str,
    day_index: int,
    published_start_index: int,
    ledger_index: int | None = None,
    window: str | None = None,
    signal: bool = False,
    stage: str | None = None,
    is_origin: bool = False,
    reason: str | None = None,
    terminal_status: str | None = None,
    details: dict[str, object] | None = None,
) -> dict[str, object]:
    day = DAYS[day_index].isoformat()
    if window is None:
        window = "warmup" if day_index < published_start_index else "published"
    record: dict[str, object] = {
        "event_id": event_id,
        "event_type": event_type,
        "category": category,
        "chain_id": chain_id,
        "listing_id": listing_id,
        "event_date": day,
        "window": window,
        "reason": reason,
        "details": details or {},
        "arm": "ZAP",
        "signal_emitted": signal,
        "signal_stage": event_type if signal else None,
        "signal_date": day if signal else None,
        "terminal_status": terminal_status,
    }
    if ledger_index is not None:
        record["ledger_index"] = ledger_index
    if category == "stage":
        record.update(
            {
                "stage": stage or event_type,
                "is_chain_origin": is_origin,
                "chain_origin": "Z_CANDIDATE",
                "chain_origin_date": day,
                "z_date": day if event_type == "Z_CANDIDATE" else None,
                "z_candidate_date": day if event_type == "Z_CANDIDATE" else None,
                "activity_date": day if event_type == "ACTIVITY_ONSET" else None,
                "activity_onset_date": day if event_type == "ACTIVITY_ONSET" else None,
                "price_confirmation_date": (
                    day if event_type == "PRICE_CONFIRMATION" else None
                ),
                "activity_lag": 1 if event_type == "ACTIVITY_ONSET" else None,
                "price_lag": 1 if event_type == "PRICE_CONFIRMATION" else None,
                "opposing_price": False,
            }
        )
    return record


def _evidence(
    *,
    chains: list[dict[str, object]],
    records: list[dict[str, object]],
    published_start_index: int = 4,
) -> dict[str, object]:
    return {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "zscore-activity-price",
        "arm": "ZAP",
        "published_window_start_date": DAYS[published_start_index].isoformat(),
        "events": chains,
        "event_records": records,
    }


def _chain(
    *,
    chain_id: str,
    listing_id: str,
    origin_index: int,
    origin_event_type: str = "Z_CANDIDATE",
    activity_index: int | None = None,
    price_index: int | None = None,
    terminal_status: str,
    terminal_index: int | None = None,
    signal: bool = False,
    signal_stage: str | None = None,
    open_at_end: bool = False,
    crossed_boundary: bool = False,
    terminal_window: str | None = None,
) -> dict[str, object]:
    z_date = DAYS[origin_index].isoformat() if origin_event_type == "Z_CANDIDATE" else None
    activity_date = DAYS[activity_index].isoformat() if activity_index is not None else None
    price_date = DAYS[price_index].isoformat() if price_index is not None else None
    origin_date = DAYS[origin_index].isoformat()
    terminal_date = (
        DAYS[terminal_index].isoformat()
        if terminal_index is not None and not open_at_end
        else None
    )
    return {
        "event_id": chain_id,
        "chain_id": chain_id,
        "listing_id": listing_id,
        "event_date": origin_date,
        "strategy_family": "zscore-activity-price",
        "chain_origin": origin_event_type,
        "opened_window": (
            "warmup" if origin_index < 4 else "published"
        ),
        "crossed_published_boundary": crossed_boundary,
        "z_date": z_date,
        "z_candidate_date": z_date,
        "activity_date": activity_date,
        "activity_onset_date": activity_date,
        "price_confirmation_date": price_date,
        "terminal_status": terminal_status,
        "terminal_date": terminal_date,
        "terminal_window": terminal_window,
        "open_at_run_end": open_at_end,
        "signal_emitted": signal,
        "signal_stage": signal_stage,
        "signal_date": price_date if signal else None,
        "observed_through_date": DAYS[-1].isoformat(),
    }


def _published_chain_records(
    chain_id: str,
    listing_id: str,
    *,
    z: int = 4,
    activity: int = 5,
    price: int = 8,
    terminal_status: str = "PRICE_CONFIRMED",
    terminal_index: int | None = 8,
    signal: bool = True,
    published_start_index: int = 4,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    chain = _chain(
        chain_id=chain_id,
        listing_id=listing_id,
        origin_index=z,
        activity_index=activity,
        price_index=price,
        terminal_status=terminal_status,
        terminal_index=terminal_index,
        signal=signal,
        signal_stage="PRICE_CONFIRMATION" if signal else None,
        terminal_window="published" if terminal_index is not None else None,
    )
    chain["opened_window"] = "published"
    records: list[dict[str, object]] = [
        _record(
            event_id=f"{chain_id}-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id=chain_id,
            listing_id=listing_id,
            day_index=z,
            published_start_index=published_start_index,
            ledger_index=0,
            is_origin=True,
        ),
        _record(
            event_id=f"{chain_id}-activity",
            event_type="ACTIVITY_ONSET",
            category="stage",
            chain_id=chain_id,
            listing_id=listing_id,
            day_index=activity,
            published_start_index=published_start_index,
            ledger_index=1,
        ),
        _record(
            event_id=f"{chain_id}-price",
            event_type="PRICE_CONFIRMATION",
            category="stage",
            chain_id=chain_id,
            listing_id=listing_id,
            day_index=price,
            published_start_index=published_start_index,
            ledger_index=2,
            signal=signal,
        ),
    ]
    if terminal_index is not None:
        records.append(
            _record(
                event_id=f"{chain_id}-terminal",
                event_type=terminal_status,
                category="terminal",
                chain_id=chain_id,
                listing_id=listing_id,
                day_index=terminal_index,
                published_start_index=published_start_index,
                ledger_index=3,
                reason=f"terminal:{terminal_status}",
                terminal_status=terminal_status,
            )
        )
        chain["terminal_event_ids"] = [f"{chain_id}-terminal"]
    else:
        chain["terminal_event_ids"] = []
    chain["stage_event_ids"] = [record["event_id"] for record in records[:3]]
    return chain, records


def _walk_keys(value: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            keys.update(_walk_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(_walk_keys(item))
    return keys


def test_stage_ledger_counts_one_signal_and_keeps_each_stage_return() -> None:
    chain, records = _published_chain_records("chain-1", A)
    evidence = _evidence(chains=[chain], records=records)
    rows = normalize_strategy_event_rows("zscore-activity-price", evidence)
    assert {row["event_type"] for row in rows} == {
        "Z_CANDIDATE",
        "ACTIVITY_ONSET",
        "PRICE_CONFIRMATION",
    }
    assert sum(1 for row in rows if row["signal_emitted"]) == 1
    assert [row["signal_stage"] for row in rows if row["signal_emitted"]] == [
        "PRICE_CONFIRMATION"
    ]

    result = evaluate_strategy_event_evidence(
        strategy_run_id="srun-stage",
        plugin_id="zscore-activity-price",
        plugin_version="0.1.0",
        event_evidence=evidence,
        strategy_input_fingerprints=[{"kind": "feature"}],
        research_clock=_clock(),
        universe=Universe.of([A]),
        horizons=(1, 5),
        cohort_start_date=DAYS[0],
        cohort_end_date=DAYS[30],
        bootstrap_replicates=25,
        bootstrap_seed=11,
    )
    assert result["event_count"] == 3
    assert result["chain_count"] == 1
    assert result["signal_emitted_count"] == 1
    assert result["event_type_counts"] == {
        "ACTIVITY_ONSET": 1,
        "PRICE_CONFIRMATION": 1,
        "Z_CANDIDATE": 1,
    }
    # Three stage observations, but exactly one emitted signal observation.
    signal_summaries = [
        item
        for item in result["horizon_summaries"]
        if item["event_type"] == "SIGNAL_EMITTED"
    ]
    assert len(signal_summaries) == 2
    assert all(item["event_count"] == 1 for item in signal_summaries)
    assert all(item["signal_emitted_count"] == 1 for item in signal_summaries)

    h1 = {
        item["event_type"]: item
        for item in result["horizon_summaries"]
        if item["horizon_days"] == 1
    }
    # Hand-computed on linear closes 10+index:
    # Z day4 (close 14) -> day5 (15): 15/14 - 1
    # Activity day5 (15) -> day6 (16): 16/15 - 1
    # Price day8 (18) -> day9 (19): 19/18 - 1
    assert h1["Z_CANDIDATE"]["mean_return"] == "0.071429"
    assert h1["ACTIVITY_ONSET"]["mean_return"] == "0.066667"
    assert h1["PRICE_CONFIRMATION"]["mean_return"] == "0.055556"
    assert h1["SIGNAL_EMITTED"]["mean_return"] == "0.055556"

    h5 = {
        item["event_type"]: item
        for item in result["horizon_summaries"]
        if item["horizon_days"] == 5
    }
    assert h5["Z_CANDIDATE"]["mean_return"] == "0.357143"  # 19/14 - 1
    assert h5["ACTIVITY_ONSET"]["mean_return"] == "0.333333"  # 20/15 - 1
    assert h5["PRICE_CONFIRMATION"]["mean_return"] == "0.277778"  # 23/18 - 1

    funnel = result["stage_funnel"]
    assert funnel["chain_count"] == 1
    assert funnel["zcandidate_count"] == 1
    assert funnel["activity_confirmed_count"] == 1
    assert funnel["price_confirmed_count"] == 1
    assert funnel["signal_emitted_count"] == 1
    assert funnel["terminal_status_counts"] == {"PRICE_CONFIRMED": 1}
    assert funnel["funnel_ratios"]["signal_emitted_over_zcandidate"] == "1.000000"
    assert funnel["stage_event_counts"] == {
        "Z_CANDIDATE": 1,
        "ACTIVITY_ONSET": 1,
        "PRICE_CONFIRMATION": 1,
    }
    assert result["statistics_method"]["primary_method"] == "date_block_bootstrap"
    assert result["statistics_method"]["primary_block_length"] == 60
    assert result["statistics_method"]["block_lengths"] == [40, 60, 80]
    for summary in result["horizon_summaries"]:
        sensitivity = summary["date_block_bootstrap"]["sensitivity"]
        assert [item["block_length"] for item in sensitivity] == [40, 60, 80]
        horizon_days = summary["horizon_days"]
        assert [item["seed"] for item in sensitivity] == [
            11 + horizon_days * 9001 + block * 131 for block in (40, 60, 80)
        ]
        assert summary["bootstrap_method"] == "date_block_percentile"
        assert summary["listing_cluster_bootstrap"]["method"] == "listing_cluster_percentile"

    all_keys = _walk_keys(result)
    assert not any(
        token in key.lower()
        for key in all_keys
        for token in ("precision", "recall", "false_positive", "accuracy")
    )


def test_stage_evaluation_preserves_oou_ooc_warmup_open_and_owner_pending_statuses() -> None:
    published_chain, published_records = _published_chain_records("pub", A)
    # B is not in the frozen evaluation universe.
    oou_chain, oou_records = _published_chain_records("oou", B, signal=False)
    oou_chain = _chain(
        chain_id="oou",
        listing_id=B,
        origin_index=4,
        terminal_status="ACTIVITY_TIMEOUT",
        terminal_index=6,
        terminal_window="published",
    )
    oou_records = [
        _record(
            event_id="oou-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id="oou",
            listing_id=B,
            day_index=4,
            published_start_index=4,
            ledger_index=4,
            is_origin=True,
        ),
        _record(
            event_id="oou-terminal",
            event_type="ACTIVITY_TIMEOUT",
            category="terminal",
            chain_id="oou",
            listing_id=B,
            day_index=6,
            published_start_index=4,
            ledger_index=5,
            reason="terminal:ACTIVITY_TIMEOUT",
            terminal_status="ACTIVITY_TIMEOUT",
        ),
    ]
    oou_chain["stage_event_ids"] = ["oou-z"]
    oou_chain["terminal_event_ids"] = ["oou-terminal"]
    # Warmup origin with a published confirmation stage -> Owner-pending cohort semantics.
    cross_chain = _chain(
        chain_id="cross",
        listing_id=A,
        origin_index=0,
        activity_index=5,
        price_index=8,
        terminal_status="PRICE_CONFIRMED",
        terminal_index=8,
        signal=True,
        signal_stage="PRICE_CONFIRMATION",
        crossed_boundary=True,
        terminal_window="published",
    )
    cross_records = [
        _record(
            event_id="cross-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id="cross",
            listing_id=A,
            day_index=0,
            published_start_index=4,
            ledger_index=6,
            is_origin=True,
        ),
        _record(
            event_id="cross-activity",
            event_type="ACTIVITY_ONSET",
            category="stage",
            chain_id="cross",
            listing_id=A,
            day_index=5,
            published_start_index=4,
            ledger_index=7,
        ),
        _record(
            event_id="cross-price",
            event_type="PRICE_CONFIRMATION",
            category="stage",
            chain_id="cross",
            listing_id=A,
            day_index=8,
            published_start_index=4,
            ledger_index=8,
            signal=True,
        ),
        _record(
            event_id="cross-terminal",
            event_type="PRICE_CONFIRMED",
            category="terminal",
            chain_id="cross",
            listing_id=A,
            day_index=8,
            published_start_index=4,
            ledger_index=9,
            reason="terminal:PRICE_CONFIRMED",
            terminal_status="PRICE_CONFIRMED",
        ),
    ]
    cross_chain["stage_event_ids"] = ["cross-z", "cross-activity", "cross-price"]
    cross_chain["terminal_event_ids"] = ["cross-terminal"]
    # Open chain remaining at run end -> explicit pending status, never fake timeout.
    open_chain = _chain(
        chain_id="open",
        listing_id=A,
        origin_index=12,
        terminal_status="PENDING_AT_RUN_END",
        terminal_index=None,
        open_at_end=True,
    )
    open_chain["opened_window"] = "published"
    open_records = [
        _record(
            event_id="open-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id="open",
            listing_id=A,
            day_index=12,
            published_start_index=4,
            ledger_index=10,
            is_origin=True,
        ),
        _record(
            event_id="open-open-record",
            event_type="OPEN_CHAIN_AT_RUN_END",
            category="open_chain",
            chain_id="open",
            listing_id=A,
            day_index=59,
            published_start_index=4,
            reason="RUN_END_OBSERVATION",
            terminal_status="PENDING_AT_RUN_END",
            stage="AWAITING_ACTIVITY_ONSET",
        ),
    ]
    open_records[1]["observed_through_date"] = DAYS[59].isoformat()
    open_chain["stage_event_ids"] = ["open-z"]
    open_chain["terminal_event_ids"] = []
    # Out-of-cohort chain: origin before the requested cohort start.
    ooc_chain = _chain(
        chain_id="ooc",
        listing_id=A,
        origin_index=1,
        terminal_status="ACTIVITY_TIMEOUT",
        terminal_index=2,
        terminal_window="warmup",
    )
    ooc_records = [
        _record(
            event_id="ooc-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id="ooc",
            listing_id=A,
            day_index=1,
            published_start_index=4,
            ledger_index=11,
            is_origin=True,
        ),
        _record(
            event_id="ooc-terminal",
            event_type="ACTIVITY_TIMEOUT",
            category="terminal",
            chain_id="ooc",
            listing_id=A,
            day_index=2,
            published_start_index=4,
            ledger_index=12,
            reason="terminal:ACTIVITY_TIMEOUT",
            terminal_status="ACTIVITY_TIMEOUT",
        ),
    ]
    ooc_chain["stage_event_ids"] = ["ooc-z"]
    ooc_chain["terminal_event_ids"] = ["ooc-terminal"]

    # Put the OOC chain before the requested cohort start.
    ooc_chain["event_date"] = "2023-12-29"
    ooc_chain["z_date"] = "2023-12-29"
    ooc_chain["z_candidate_date"] = "2023-12-29"
    ooc_chain["terminal_date"] = "2023-12-30"
    ooc_records[0]["event_date"] = "2023-12-29"
    ooc_records[1]["event_date"] = "2023-12-30"

    evidence = _evidence(
        chains=[published_chain, oou_chain, cross_chain, open_chain, ooc_chain],
        records=(
            published_records
            + oou_records
            + cross_records
            + open_records
            + ooc_records
        ),
        published_start_index=4,
    )
    result = evaluate_strategy_event_evidence(
        strategy_run_id="srun-stage",
        plugin_id="zscore-activity-price",
        plugin_version="0.1.0",
        event_evidence=evidence,
        strategy_input_fingerprints=[],
        research_clock=_clock(),
        universe=Universe.of([A]),
        horizons=(1,),
        cohort_start_date=DAYS[0],
        cohort_end_date=DAYS[30],
        event_universe_contains=lambda listing, _day: listing == A,
        bootstrap_replicates=0,
    )
    summary = next(
        item
        for item in result["horizon_summaries"]
        if item["event_type"] == "Z_CANDIDATE"
    )
    # 5 Z stage rows: published OK, OOU, warmup origin, open-at-run-end, OOC.
    assert summary["event_count"] == 5
    assert summary["observation_status_counts"] == {
        STATUS_OK: 1,
        STATUS_OUT_OF_UNIVERSE: 1,
        STATUS_OUT_OF_COHORT: 1,
        STATUS_WARMUP_WINDOW: 1,
        STATUS_PENDING_OWNER_OPEN_CHAIN: 1,
    }
    assert summary["sample_count"] == 1
    assert summary["excluded_count"] == 4
    assert summary["pending_owner_semantics_counts"] == {
        "run_end_open_chain_censoring": 1,
    }
    activity_summary = next(
        item
        for item in result["horizon_summaries"]
        if item["event_type"] == "ACTIVITY_ONSET"
    )
    assert activity_summary["observation_status_counts"] == {
        STATUS_OK: 1,
        STATUS_PENDING_OWNER_COHORT_SEMANTICS: 1,
    }
    assert activity_summary["pending_owner_semantics_counts"] == {
        "warmup_candidate_to_published_window": 1,
    }
    pending = result["stage_funnel"]["pending_owner_semantics"]
    assert pending["chain_count"] == 2
    assert {item["chain_id"] for item in pending["chains"]} == {"open", "cross"}
    assert "run-end open-chain" in pending["minimal_owner_question"]
    assert "warmup-candidate-to-published-window" in pending["minimal_owner_question"]
    assert result["signal_emitted_count"] == 2


def test_stage_evaluation_keeps_no_bar_and_not_matured_without_zero_fill() -> None:
    chain = _chain(
        chain_id="no-bar",
        listing_id=A,
        origin_index=4,
        terminal_status="ACTIVITY_TIMEOUT",
        terminal_index=8,
        terminal_window="published",
    )
    records = [
        _record(
            event_id="no-bar-z",
            event_type="Z_CANDIDATE",
            category="stage",
            chain_id="no-bar",
            listing_id=A,
            day_index=4,
            published_start_index=4,
            ledger_index=0,
            is_origin=True,
        ),
        _record(
            event_id="no-bar-terminal",
            event_type="ACTIVITY_TIMEOUT",
            category="terminal",
            chain_id="no-bar",
            listing_id=A,
            day_index=8,
            published_start_index=4,
            ledger_index=1,
            reason="terminal:ACTIVITY_TIMEOUT",
            terminal_status="ACTIVITY_TIMEOUT",
        ),
    ]
    chain["stage_event_ids"] = ["no-bar-z"]
    chain["terminal_event_ids"] = ["no-bar-terminal"]
    evidence = _evidence(chains=[chain], records=records)
    clock = _clock(missing={DAYS[5]})
    result = evaluate_strategy_event_evidence(
        strategy_run_id="srun-stage",
        plugin_id="zscore-activity-price",
        plugin_version="0.1.0",
        event_evidence=evidence,
        strategy_input_fingerprints=[],
        research_clock=clock,
        universe=Universe.of([A]),
        horizons=(1, 100),
        cohort_start_date=DAYS[0],
        cohort_end_date=DAYS[30],
        bootstrap_replicates=0,
    )
    by_horizon = {
        item["horizon_days"]: item
        for item in result["horizon_summaries"]
        if item["event_type"] == "Z_CANDIDATE"
    }
    assert by_horizon[1]["observation_status_counts"] == {STATUS_NO_BAR: 1}
    assert by_horizon[1]["sample_count"] == 0
    assert by_horizon[1]["mean_return"] is None
    assert by_horizon[1]["win_rate"] is None
    assert by_horizon[100]["observation_status_counts"] == {STATUS_NOT_MATURED: 1}
    assert by_horizon[100]["sample_count"] == 0
    assert by_horizon[100]["mean_return"] is None


def test_date_block_bootstrap_uses_shared_blocks_seeds_and_paired_differences() -> None:
    days = DAYS[:10]
    arm_events = {
        "A": [(days[0], 0.10), (days[5], 0.30)],
        "B": [(days[0], 0.00), (days[9], 0.20)],
    }
    first = compare_arms_date_block_bootstrap(
        arm_events,
        calendar_days=days,
        comparisons=(("A", "B"),),
        block_lengths=(2, 4, 6),
        primary_block_length=2,
        replicates=50,
        seed=7,
    )
    second = compare_arms_date_block_bootstrap(
        arm_events,
        calendar_days=days,
        comparisons=(("A", "B"),),
        block_lengths=(2, 4, 6),
        primary_block_length=2,
        replicates=50,
        seed=7,
    )
    assert first == second
    assert first["method"] == "date_block_percentile_paired"
    assert first["common_date_blocks"] is True
    blocks = {item["block_length"]: item for item in first["block_results"]}
    assert blocks[2]["block_count"] == 5
    assert blocks[4]["block_count"] == 3
    assert blocks[6]["block_count"] == 2
    assert blocks[2]["seed"] == 7 + 2 * 131
    comparison = blocks[2]["comparisons"][0]
    assert comparison["left_mean"] == "0.200000"
    assert comparison["right_mean"] == "0.100000"
    assert comparison["mean_difference"] == "0.100000"
    assert comparison["bootstrap_differences_count"] > 0
    assert comparison["raw_p_value"] is not None
    assert comparison["holm_adjusted_p_value"] is not None
    assert 0.0 <= comparison["raw_p_value"] <= 1.0
    assert 0.0 <= comparison["holm_adjusted_p_value"] <= 1.0

    other = compare_arms_date_block_bootstrap(
        arm_events,
        calendar_days=days,
        comparisons=(("A", "B"),),
        block_lengths=(2,),
        primary_block_length=2,
        replicates=50,
        seed=8,
    )
    assert other["block_results"][0]["seed"] != blocks[2]["seed"]

    # Date block assignment is by consecutive official-day index, NOT by date value.
    sums, counts, block_count = __import__(
        "nooshare_core.backtest.historical_runtime.cpo_event_evaluation",
        fromlist=["_block_sums_counts"],
    )._block_sums_counts([(0, 0.1), (2, 0.3), (3, 0.5)], 2, 4)
    assert block_count == 2
    assert sums == pytest.approx([0.1, 0.8])
    assert counts == [1, 2]
    ci = _date_block_ci_from_indexed(
        [(0, 0.1), (2, 0.3)],
        day_count=4,
        block_length=2,
        replicates=2,
        seed=1,
        draws=((0, 0), (1, 1)),
    )
    assert ci["block_count"] == 2
    assert ci["bootstrap_means_count"] == 2
    assert ci["mean_ci_lower"] == pytest.approx(0.105)
    assert ci["mean_ci_upper"] == pytest.approx(0.295)


def test_known_truth_coverage_simulation_reports_400_reps_mcse_and_failed_gate_honestly() -> None:
    with pytest.raises(ValueError, match="at least 400"):
        run_known_truth_coverage_simulation(replicates=20)
    result = run_known_truth_coverage_simulation()
    assert result["replicates_per_configuration"] == 400
    assert result["method"]["minimum_replicates_per_configuration"] == 400
    assert result["method"]["generator"] != result["method"]["estimator"]
    assert result["gate"]["criterion"].startswith("empirical coverage >= nominal 95%")
    assert "true_mean" in result["method"]["oracle"]
    assert result["gate"]["passed"] == (
        not result["gate"]["failed_configurations"]
    )
    for scenario, payload in result["scenarios"].items():
        assert set(payload["block_results"]) == {"40", "60", "80"}
        for block, item in payload["block_results"].items():
            assert item["replicates"] == 400
            coverage = item["covered"] / 400
            assert item["coverage"] == round(coverage, 6)
            expected_mcse = math.sqrt(coverage * (1 - coverage) / 400)
            assert item["mcse"] == round(expected_mcse, 6)
            assert item["meets_nominal_coverage"] is (coverage >= 0.95)
            if coverage < 0.95:
                assert f"{scenario}:{block}" in result["gate"]["failed_configurations"]
