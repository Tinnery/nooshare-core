"""Signal Evaluation persistence integration (real PostgreSQL).

Proves the research-only mode lands in its own tables, keeps its honest
non-observations as NULL, and is insert-only like every other published fact.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import psycopg
import pytest

from nooshare_core.backtest.historical_runtime.cpo_event_evaluation import (
    evaluate_strategy_event_evidence,
)
from nooshare_core.backtest.historical_runtime.evaluation_store import (
    EvaluationConflictError,
    evaluation_content_hash,
    publish_signal_evaluation,
)
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.signal_evaluation import (
    EvaluationConfig,
    evaluate_signal_dataset,
)
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import B0_END, B0_START, build_dual_series_fixture

SRUN = "srun-eval-it"
LISTING = str(uuid.uuid5(uuid.NAMESPACE_URL, "evaluation-it-listing"))
HORIZONS = (1, 2, 3, 5)


def _result(evaluation_run_id: str, horizons: tuple[int, ...] = HORIZONS):
    dual = build_dual_series_fixture()
    raw = tuple(replace(b, listing_id=LISTING) for b in dual.raw_bars)
    hfq = tuple(replace(b, listing_id=LISTING) for b in dual.hfq_bars)
    research = dual.clock_for(hfq, "market.daily_bar_hfq")
    assert raw  # the Raw series exists but is deliberately NOT used here
    dataset = SignalDataset.of(
        [Signal(SRUN, LISTING, date(2024, 1, 2), SignalAction.ENTRY)],
        strategy_run_id=SRUN,
    )
    return evaluate_signal_dataset(
        dataset,
        research,
        evaluation_run_id=evaluation_run_id,
        config=EvaluationConfig(horizons=horizons),
        universe=Universe.of([LISTING]),
        start_date=B0_START,
        end_date=date(2024, 1, 5),
    )


@pytest.fixture
def published(require_database: str):
    db_url = require_database
    evaluation_run_id = f"eval-it-{uuid.uuid4().hex[:10]}"
    result = _result(evaluation_run_id)
    publication = publish_signal_evaluation(db_url, result)
    try:
        yield db_url, evaluation_run_id, result, publication
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            )
            conn.commit()


def test_evaluation_is_published_with_its_own_identity(published) -> None:
    db_url, evaluation_run_id, result, publication = published
    assert publication.outcome == "published"
    assert publication.row_count == len(result.rows) == 4
    assert publication.summary_count == len(result.summaries) == 4

    with psycopg.connect(db_url) as conn:
        head = conn.execute(
            "SELECT strategy_run_id, strategy_run_content_hash, price_convention, "
            "reference_basis, horizons, universe_size, signal_count, row_count, "
            "replayability, result_content_hash, start_date, end_date, "
            "observation_start_date, observation_end_date, event_evaluation "
            "FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
            (evaluation_run_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT horizon_days, status, forward_return FROM backtest.signal_forward_return "
            "WHERE evaluation_run_id = %s ORDER BY horizon_days",
            (evaluation_run_id,),
        ).fetchall()
        summaries = conn.execute(
            "SELECT horizon_days, sample_count, excluded_count, mean_return, exclusions "
            "FROM backtest.signal_evaluation_summary WHERE evaluation_run_id = %s "
            "ORDER BY horizon_days",
            (evaluation_run_id,),
        ).fetchall()
        # no account facts were created by a research-mode run
        account_rows = conn.execute(
            "SELECT (SELECT count(*) FROM backtest.backtest_run WHERE backtest_run_id = %s) "
            "+ (SELECT count(*) FROM backtest.order_event WHERE backtest_run_id = %s) "
            "+ (SELECT count(*) FROM backtest.cash_ledger WHERE backtest_run_id = %s)",
            (evaluation_run_id, evaluation_run_id, evaluation_run_id),
        ).fetchone()[0]

    assert head[0] == SRUN
    assert head[1] == result.strategy_run_ref.content_hash
    assert head[2] == "hfq_research" and head[3] == "decision_close"
    assert head[4] == list(HORIZONS)
    assert head[5] == 1 and head[6] == 1 and head[7] == 4
    assert head[8] == "LIMITED"
    assert head[9] == evaluation_content_hash(result)
    assert head[14] is None
    # Cohort Window and Observation Window are persisted separately.
    assert head[10] == B0_START and head[11] == date(2024, 1, 5)
    assert head[12] == B0_START and head[13] == B0_END
    assert account_rows == 0

    # horizon 1 observed (+10%), horizon 2 blocked by the missing bar,
    # horizon 3 observed (+30%), horizon 5 beyond the window
    assert [(r[0], r[1], r[2]) for r in rows] == [
        (1, "OK", Decimal("0.10000000")),
        (2, "NO_BAR", None),
        (3, "OK", Decimal("0.30000000")),
        (5, "NOT_MATURED", None),
    ]
    assert [(s[0], s[1], s[2], s[3]) for s in summaries] == [
        (1, 1, 0, Decimal("0.10000000")),
        (2, 0, 1, None),
        (3, 1, 0, Decimal("0.30000000")),
        (5, 0, 1, None),
    ]
    assert summaries[1][4] == {"NO_BAR": 1}
    assert summaries[3][4] == {"NOT_MATURED": 1}


def test_republishing_identical_content_is_a_duplicate(published) -> None:
    db_url, evaluation_run_id, result, _ = published
    again = publish_signal_evaluation(db_url, result)
    assert again.outcome == "duplicate"
    assert again.row_count == 0
    with psycopg.connect(db_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM backtest.signal_forward_return "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            ).fetchone()[0]
            == 4
        )


def test_conflicting_content_is_rejected(published) -> None:
    db_url, evaluation_run_id, _, _ = published
    conflicting = _result(evaluation_run_id, horizons=(1,))
    with pytest.raises(EvaluationConflictError, match="immutable"):
        publish_signal_evaluation(db_url, conflicting)


def test_database_refuses_to_overwrite_an_evaluation(published) -> None:
    db_url, evaluation_run_id, _, _ = published
    with psycopg.connect(db_url) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.signal_evaluation_run SET row_count = 999 "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            )
        conn.rollback()
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.signal_forward_return SET forward_return = 9 "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            )
        conn.rollback()


def test_cpo_event_evaluation_summary_is_persisted_as_an_immutable_run_value(
    require_database: str,
) -> None:
    db_url = require_database
    evaluation_run_id = f"eval-event-it-{uuid.uuid4().hex[:10]}"
    event_summary = {
        "schema_version": "cpo-event-evaluation-v1",
        "source": {
            "strategy_run_id": SRUN,
            "plugin_id": "change-point-onset",
            "plugin_version": "0.1.0",
            "event_evidence_sha256": "a" * 64,
        },
        "event_count": 3,
        "event_type_counts": {
            "ACTIVITY_TRIGGER": 2,
            "DETECTOR_CANDIDATE": 1,
        },
        "horizon_summaries": [
            {
                "event_type": "ACTIVITY_TRIGGER",
                "horizon_days": 1,
                "event_count": 2,
                "sample_count": 1,
                "excluded_count": 1,
                "observation_status_counts": {"OK": 1, "OUT_OF_UNIVERSE": 1},
            }
        ],
    }
    result = replace(_result(evaluation_run_id), event_evaluation=event_summary)
    try:
        publication = publish_signal_evaluation(db_url, result)
        assert publication.outcome == "published"
        with psycopg.connect(db_url) as conn:
            stored = conn.execute(
                "SELECT event_evaluation FROM backtest.signal_evaluation_run "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            ).fetchone()[0]
            assert stored == event_summary
            with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
                conn.execute(
                    "UPDATE backtest.signal_evaluation_run SET event_evaluation = '{}'::jsonb "
                    "WHERE evaluation_run_id = %s",
                    (evaluation_run_id,),
                )
            conn.rollback()
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            )
            conn.commit()


def _stage_event_evidence_for_fixture() -> dict[str, object]:
    published_start = "2024-01-02"
    chain_id = "chain-it-1"

    def record(
        event_id: str,
        event_type: str,
        category: str,
        day: str,
        ledger_index: int,
        *,
        signal: bool = False,
        origin: bool = False,
        terminal_status: str | None = None,
    ) -> dict[str, object]:
        item: dict[str, object] = {
            "event_id": event_id,
            "event_type": event_type,
            "category": category,
            "chain_id": chain_id,
            "listing_id": LISTING,
            "event_date": day,
            "window": "published",
            "reason": f"{category}:{event_type}",
            "details": {},
            "arm": "ZAP",
            "ledger_index": ledger_index,
            "signal_emitted": signal,
            "signal_stage": event_type if signal else None,
            "signal_date": day if signal else None,
            "terminal_status": terminal_status,
        }
        if category == "stage":
            item.update(
                {
                    "stage": event_type,
                    "is_chain_origin": origin,
                    "chain_origin": "Z_CANDIDATE",
                    "chain_origin_date": "2024-01-02",
                    "z_date": "2024-01-02",
                    "z_candidate_date": "2024-01-02",
                    "activity_date": day if event_type == "ACTIVITY_ONSET" else None,
                    "activity_onset_date": (
                        day if event_type == "ACTIVITY_ONSET" else None
                    ),
                    "price_confirmation_date": (
                        day if event_type == "PRICE_CONFIRMATION" else None
                    ),
                    "activity_lag": 1 if event_type == "ACTIVITY_ONSET" else None,
                    "price_lag": 2 if event_type == "PRICE_CONFIRMATION" else None,
                    "opposing_price": False,
                }
            )
        return item

    records = [
        record("it-z", "Z_CANDIDATE", "stage", "2024-01-02", 0, origin=True),
        record("it-a", "ACTIVITY_ONSET", "stage", "2024-01-03", 1),
        record(
            "it-p",
            "PRICE_CONFIRMATION",
            "stage",
            "2024-01-05",
            2,
            signal=True,
        ),
        record(
            "it-t",
            "PRICE_CONFIRMED",
            "terminal",
            "2024-01-05",
            3,
            terminal_status="PRICE_CONFIRMED",
        ),
    ]
    chain = {
        "event_id": chain_id,
        "chain_id": chain_id,
        "listing_id": LISTING,
        "event_date": "2024-01-02",
        "strategy_family": "zscore-activity-price",
        "chain_origin": "Z_CANDIDATE",
        "opened_window": "published",
        "crossed_published_boundary": False,
        "z_date": "2024-01-02",
        "z_candidate_date": "2024-01-02",
        "activity_date": "2024-01-03",
        "activity_onset_date": "2024-01-03",
        "price_confirmation_date": "2024-01-05",
        "terminal_status": "PRICE_CONFIRMED",
        "terminal_date": "2024-01-05",
        "terminal_window": "published",
        "open_at_run_end": False,
        "signal_emitted": True,
        "signal_stage": "PRICE_CONFIRMATION",
        "signal_date": "2024-01-05",
    }
    return {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "zscore-activity-price",
        "arm": "ZAP",
        "published_window_start_date": published_start,
        "cohort_window": {
            "start_date": "2024-01-02",
            "end_date": "2024-01-05",
        },
        "driven_window": {
            "start_date": "2024-01-02",
            "end_date": "2024-01-05",
        },
        "explanation": "fixture for persistence readback/hash test",
        "events": [chain],
        "event_records": records,
    }


def _canonical_sha256(value: object) -> str:
    payload = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def test_real_stage_event_evaluation_readback_hash_and_tamper_detection(
    require_database: str,
) -> None:
    db_url = require_database
    evaluation_run_id = f"eval-stage-event-it-{uuid.uuid4().hex[:10]}"
    dual = build_dual_series_fixture()
    hfq = tuple(replace(b, listing_id=LISTING) for b in dual.hfq_bars)
    research = dual.clock_for(hfq, "market.daily_bar_hfq")
    evidence = _stage_event_evidence_for_fixture()
    event_evaluation = evaluate_strategy_event_evidence(
        strategy_run_id=SRUN,
        plugin_id="zscore-activity-price",
        plugin_version="0.1.0",
        event_evidence=evidence,
        strategy_input_fingerprints=[{"kind": "feature"}],
        research_clock=research,
        universe=Universe.of([LISTING]),
        horizons=HORIZONS,
        cohort_start_date=date(2024, 1, 2),
        cohort_end_date=date(2024, 1, 5),
        bootstrap_replicates=30,
        bootstrap_seed=19,
    )
    result = replace(_result(evaluation_run_id), event_evaluation=event_evaluation)
    expected_hash = evaluation_content_hash(result)
    expected_event_hash = _canonical_sha256(event_evaluation)
    try:
        publication = publish_signal_evaluation(db_url, result)
        assert publication.outcome == "published"
        assert publication.result_content_hash == expected_hash
        with psycopg.connect(db_url) as conn:
            stored = conn.execute(
                "SELECT event_evaluation, result_content_hash "
                "FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            ).fetchone()
            row_count = conn.execute(
                "SELECT count(*) FROM backtest.signal_forward_return "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            ).fetchone()[0]
            summary_count = conn.execute(
                "SELECT count(*) FROM backtest.signal_evaluation_summary "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            ).fetchone()[0]
        assert stored is not None
        stored_event, stored_hash = stored
        assert stored_event == event_evaluation
        assert stored_hash == expected_hash
        assert _canonical_sha256(stored_event) == expected_event_hash
        assert row_count == 4
        assert summary_count == len(HORIZONS)
        assert stored_event["event_type_counts"]["PRICE_CONFIRMATION"] == 1
        assert stored_event["signal_emitted_count"] == 1

        # Controlled in-memory perturbation of the stored JSONB proves the
        # read-back digest check and publish conflict guard are not no-ops.
        tampered = json.loads(json.dumps(stored_event))
        tampered["event_count"] = int(tampered["event_count"]) + 1
        assert _canonical_sha256(tampered) != expected_event_hash
        with pytest.raises(EvaluationConflictError, match="immutable"):
            publish_signal_evaluation(
                db_url, replace(result, event_evaluation=tampered)
            )
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            )
            conn.commit()
