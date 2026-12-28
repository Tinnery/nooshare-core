"""Disposable PostgreSQL acceptance for frozen CPO event evidence.

The complete CPO event ledger lives in the immutable StrategyRun summary. This
test drives the production ZAP state machine, publishes the run through the
production writer, then re-reads the JSONB and recomputes the canonical SHA-256
from the stored bytes alone. It never touches a shared database.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import psycopg
from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, TradingCalendar
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe

import nooshare_core.strategy.experiments.change_point  # noqa: F401
from nooshare_core.strategy.infrastructure.feature_reader import FeatureSlice, FeatureSliceSet
from nooshare_core.strategy.infrastructure.lab_persistence import persist_strategy_run
from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    StrategyRunRecord,
    build_dataset_ref,
    validate_identity,
    validate_signals,
)
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.zscore_activity_price.params import ZScoreActivityPriceParams
from nooshare_core.strategy.theses.zscore_activity_price.plugin import (
    ACTIVITY_COLUMN,
    BASELINE_COLUMN,
    RETURN_COLUMN,
    ZScoreActivityPriceThesis,
)

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
LISTINGS = (L1, L2)
CROSS = 10.0
QUIET = 0.0


def _weekdays(count: int, start: date = date(2024, 1, 2)) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _context(
    day: date,
    days: list[date],
    z: dict[str, float | None],
    amount: dict[str, float | None],
    ret: dict[str, float | None],
) -> ThesisContext:
    bars = [
        Bar(
            listing_id=listing,
            trade_date=bar_day,
            open=Decimal(10),
            high=Decimal(11),
            low=Decimal(9),
            close=Decimal(10),
            volume=1000,
        )
        for listing in LISTINGS
        for bar_day in days
    ]
    market = CrossSectionContext(
        as_of_date=day,
        universe=Universe.of(LISTINGS),
        _bar_store=DailyBarStore(bars=bars),
        calendar=TradingCalendar(trading_days=days),
    )
    slices = []
    for column, values in (
        (BASELINE_COLUMN, z),
        (ACTIVITY_COLUMN, amount),
        (RETURN_COLUMN, ret),
    ):
        slices.append(
            FeatureSlice(
                trade_date=day,
                column=column,
                values={
                    listing: Decimal(str(value))
                    for listing, value in values.items()
                    if value is not None
                },
                observed_listings=frozenset(values),
            )
        )
    return ThesisContext(
        market=market, features=FeatureSliceSet(trade_date=day, slices=tuple(slices))
    )


def _canonical_evidence_sha256(evidence: dict) -> str:
    payload = {
        key: value
        for key, value in evidence.items()
        if key not in ("event_evidence_sha256", "canonical_evidence_sha256")
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def test_zap_event_evidence_round_trips_through_postgres_jsonb(warehouse_db: str) -> None:
    days = _weekdays(20)
    z = [{listing: (2.5 if index in (1, 2, 3) else QUIET) for listing in LISTINGS}
         for index in range(len(days))]
    amount = [{listing: (CROSS if index == 4 else QUIET) for listing in LISTINGS}
              for index in range(len(days))]
    ret = [{listing: (CROSS if index == 7 else QUIET) for listing in LISTINGS}
           for index in range(len(days))]

    run_id = f"srun-cpo-evidence-{uuid.uuid4().hex[:10]}"
    universe = Universe.of(LISTINGS)
    universe_manifest = {
        "source": "legacy_static",
        "listing_ids": list(LISTINGS),
        "content_hash": universe.content_hash(),
        "tag": universe.tag(),
    }
    research_plan = {
        "date_scope": {
            "signal_start": days[2].isoformat(),
            "signal_end": days[-1].isoformat(),
            "warmup_days": 2,
        }
    }
    research_plan_sha256 = hashlib.sha256(
        json.dumps(
            research_plan,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    thesis = ZScoreActivityPriceThesis(run_id, ZScoreActivityPriceParams(arm="ZAP"))
    thesis.bind_run_context(
        universe_manifest=universe_manifest,
        universe_listing_ids=LISTINGS,
        cohort_start_date=days[2],
        cohort_end_date=days[-1],
        driven_start_date=days[0],
        driven_end_date=days[-1],
        warmup_days=2,
        input_fingerprints=(
            {
                "kind": "feature",
                "source_product": "indicators.listing_change_point_features",
                "producer_run_id": str(uuid.UUID(int=123)),
                "feature_version": "cpo-feature-v1",
                "source_fingerprint": "a" * 64,
                "content_hash": "b" * 64,
            },
        ),
        research_plan_sha256=research_plan_sha256,
        identity_completeness="COMPLETE",
        source_product="market.daily_bar_hfq",
        exit_policy="hold-to-end",
        strategy_repo_commit_hash="d" * 40,
        plugin_artifact_sha256="e" * 64,
        contract_version=PLUGIN_CONTRACT_VERSION,
    )

    signals = []
    selections = []
    decision_days = []
    for index, day in enumerate(days):
        if index == 2:
            thesis.begin_published_window(day)
        context = _context(day, days, z[index], amount[index], ret[index])
        batch = thesis.generate_decision(context)
        if day >= days[2]:
            decision_days.append(day)
            selections.extend(batch.selections)
            signals.extend(batch.signals)

    snapshot = thesis.state_snapshot()
    evidence = snapshot["event_evidence"]
    assert evidence["boundary"]["published_start_date"] == days[2].isoformat()
    assert len(evidence["events"]) == 2
    assert {item["terminal_status"] for item in evidence["events"]} == {
        "PRICE_CONFIRMED"
    }
    assert any(
        record.get("category") == "boundary"
        for record in evidence["event_records"]
    )
    assert len(signals) == 2
    assert {signal.signal_date for signal in signals} == {days[7]}

    record = StrategyRunRecord(
        strategy_run_id=run_id,
        plugin_id="zscore-activity-price",
        plugin_version=ZScoreActivityPriceThesis.PLUGIN_VERSION,
        strategy_repo_commit_hash="d" * 40,
        plugin_artifact_sha256="e" * 64,
        contract_version=PLUGIN_CONTRACT_VERSION,
        identity_verification="VERIFIED",
        params=ZScoreActivityPriceParams(arm="ZAP").canonical(),
        param_schema_version="1",
        universe_listing_ids=LISTINGS,
        universe_content_hash=universe.content_hash(),
        universe_manifest=universe_manifest,
        start_date=days[2],
        end_date=days[-1],
        input_fingerprints=tuple(evidence["input_fingerprints"]),
        exit_policy="hold-to-end",
        warmup_days=2,
        result_summary={
            "thesis_state": snapshot,
            "params_sha256": evidence["params_sha256"],
            "research_plan": research_plan,
            "research_plan_sha256": research_plan_sha256,
            "identity_completeness": "COMPLETE",
        },
    )
    validate_identity(record)
    ordered = validate_signals(
        signals,
        record,
        selections=tuple(selections),
        decision_days=tuple(decision_days),
    )
    dataset = build_dataset_ref(
        ordered,
        record,
        selections=tuple(selections),
        decision_days=tuple(decision_days),
    )
    persist_strategy_run(
        warehouse_db,
        record=record,
        signals=ordered,
        dataset=dataset,
        selections=tuple(selections),
        decision_days=tuple(decision_days),
    )

    with psycopg.connect(warehouse_db) as conn:
        stored = conn.execute(
            "SELECT result_summary FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = %s",
            (run_id,),
        ).fetchone()[0]

    stored_evidence = stored["thesis_state"]["event_evidence"]
    assert stored_evidence == evidence
    recomputed = _canonical_evidence_sha256(stored_evidence)
    assert recomputed == evidence["event_evidence_sha256"]
    assert recomputed == evidence["canonical_evidence_sha256"]

    # Backtest's independent fail-closed reader consumes the persisted JSONB
    # through the real PostgreSQL row and validates every identity/boundary rule.
    from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader

    reader_evidence = PgSignalDatasetReader(warehouse_db).read_strategy_run_event_evidence(
        run_id
    )
    assert reader_evidence is not None
    assert reader_evidence.plugin_id == "zscore-activity-price"
    assert reader_evidence.event_evidence == stored_evidence
    assert reader_evidence.universe_listing_ids == LISTINGS
    assert reader_evidence.universe_membership_hash == universe.content_hash()
