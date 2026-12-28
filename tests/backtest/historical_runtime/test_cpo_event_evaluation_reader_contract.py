from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from nooshare_core.backtest.historical_runtime.pg import (
    CPO_EVENT_PLUGIN_IDS,
    PgSignalDatasetReader,
    StrategyRunEventEvidence,
)


class _Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, _query, _params):
        return _Cursor(self.row)


def _reader_for(monkeypatch, row):
    from nooshare_core.warehouse.repositories.backtest import strategy_run_queries

    reader = PgSignalDatasetReader("postgresql://unused")
    monkeypatch.setattr(
        strategy_run_queries,
        "read_strategy_run_event_header_row",
        lambda db_url, strategy_run_id: row,
    )
    return reader


def test_strategy_run_event_evidence_reads_completed_cpo_snapshot_read_only(monkeypatch):
    evidence = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "change-point-onset",
        "arm": "E",
        "activity_triggers": [],
        "candidate_events": [],
    }
    fingerprints = [{"product": "cpo-feature-v1", "sha256": "a" * 64}]
    reader = _reader_for(
        monkeypatch,
        ("change-point-onset", "0.1.0", "COMPLETED",
         {"thesis_state": {"event_evidence": evidence}}, fingerprints),
    )
    result = reader.read_strategy_run_event_evidence("srun-cpo")
    assert result == StrategyRunEventEvidence(
        strategy_run_id="srun-cpo",
        plugin_id="change-point-onset",
        plugin_version="0.1.0",
        event_evidence=evidence,
        input_fingerprints=tuple(fingerprints),
    )
    assert result is not None
    with pytest.raises(FrozenInstanceError):
        result.plugin_id = "other"  # type: ignore[misc]


def test_non_cpo_strategy_run_has_no_event_evidence_contract(monkeypatch):
    reader = _reader_for(
        monkeypatch,
        ("zscore-topn", "1.0.0", "COMPLETED", {"thesis_state": {}}, []),
    )
    assert reader.read_strategy_run_event_evidence("srun-zscore") is None


def test_cpo_strategy_run_fails_closed_when_event_evidence_is_missing(monkeypatch):
    reader = _reader_for(
        monkeypatch,
        ("change-point-onset", "0.1.0", "COMPLETED", {"thesis_state": {}}, []),
    )
    with pytest.raises(Exception, match="no frozen thesis_state.event_evidence"):
        reader.read_strategy_run_event_evidence("srun-old-cpo")


def test_cpo_strategy_run_must_be_completed_before_evaluation(monkeypatch):
    reader = _reader_for(
        monkeypatch,
        ("change-point-onset", "0.1.0", "RUNNING",
         {"thesis_state": {"event_evidence": {
             "schema_version": "cpo-event-evidence-v1",
             "strategy_family": "change-point-onset",
             "activity_triggers": [],
             "candidate_events": [],
         }}}, []),
    )
    with pytest.raises(Exception, match="is not COMPLETED"):
        reader.read_strategy_run_event_evidence("srun-running-cpo")


def test_cpo_plugin_allowlist_is_exact():
    assert CPO_EVENT_PLUGIN_IDS == {
        "change-point-onset",
        "zscore-activity-price",
    }


# ---------------------------------------------------------------------------
# Real Strategy-shaped zscore-activity-price event ledger contract
# ---------------------------------------------------------------------------


import copy  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402

from nooshare_core.backtest.historical_runtime.pg import PreflightError  # noqa: E402
from nooshare_core.backtest.historical_runtime.universe import Universe  # noqa: E402

_IDS = [
    "00000000-0000-0000-0000-000000000001",
    "00000000-0000-0000-0000-000000000002",
]
_RUN_ID = "srun-test"
_LISTING = _IDS[0]
_CHAIN = "e32a39fc519299024a683493b27c3c9c2c220c3e00352b02f1f139763e42d88b"


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _sha(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _seal_stage_evidence(evidence: dict[str, object]) -> dict[str, object]:
    evidence["ledger_sha256"] = _sha(evidence["event_records"])
    evidence.pop("event_evidence_sha256", None)
    evidence.pop("canonical_evidence_sha256", None)
    digest = _sha(evidence)
    evidence["event_evidence_sha256"] = digest
    evidence["canonical_evidence_sha256"] = digest
    return evidence


def _stage_baseline() -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    listing_ids = list(_IDS)
    universe = Universe.of(listing_ids)
    manifest = {
        "source": "legacy_static",
        "listing_ids": listing_ids,
        "content_hash": universe.content_hash(),
        "tag": universe.tag(),
    }
    params = {
        "arm": "ZAP",
        "top_n": 10,
        "baseline_period": 20,
        "baseline_threshold": 2.0,
        "cusum_allowance": 0.5,
        "cusum_threshold": 5.0,
        "refractory_days": 40,
        "z_to_activity_window_days": 20,
        "activity_to_price_window_days": 20,
        "z_to_price_window_days": 20,
    }
    params_sha = _sha(params)
    plan = {
        "date_scope": {
            "signal_start": "2024-01-02",
            "signal_end": "2024-03-01",
            "warmup_days": 10,
        }
    }
    plan_sha = _sha(plan)
    fingerprints = [
        {
            "kind": "feature",
            "source_product": "indicators.listing_change_point_features",
            "producer_run_id": "00000000-0000-4000-8000-000000000123",
            "feature_version": "cpo-feature-v1",
            "source_fingerprint": "a" * 64,
            "content_hash": "b" * 64,
        }
    ]
    fp_sha = _sha(fingerprints)
    identity = {
        "strategy_run_id": _RUN_ID,
        "plugin_id": "zscore-activity-price",
        "plugin_version": "0.1.0",
        "arm": "ZAP",
        "params_sha256": params_sha,
        "experiment_id": "exp-cpo-1",
        "variant_id": "var-cpo-1",
        "universe_dataset_id": None,
        "universe_membership_hash": universe.content_hash(),
        "input_fingerprints_sha256": fp_sha,
    }

    def stage(
        index: int,
        event_id: str,
        stage_name: str,
        day: str,
        *,
        origin: bool = False,
        signal: bool = False,
        z_date: str | None = "2024-01-03",
        activity_date: str | None = None,
        price_date: str | None = None,
        activity_lag: int | None = None,
        price_lag: int | None = None,
    ) -> dict[str, object]:
        return {
            **identity,
            "category": "stage",
            "event_id": event_id,
            "event_type": stage_name,
            "stage": stage_name,
            "chain_id": _CHAIN,
            "listing_id": _LISTING,
            "event_date": day,
            "window": "warmup" if day < "2024-01-05" else "published",
            "ledger_index": index,
            "reason": f"stage:{stage_name}",
            "is_chain_origin": origin,
            "chain_origin": "Z_CANDIDATE",
            "chain_origin_date": "2024-01-03",
            "z_date": z_date,
            "z_candidate_date": z_date,
            "activity_date": activity_date,
            "activity_onset_date": activity_date,
            "price_confirmation_date": price_date,
            "activity_lag": activity_lag,
            "price_lag": price_lag,
            "z_value": 2.5 if stage_name == "Z_CANDIDATE" else (2.5 if z_date else None),
            "activity_value": 10.0 if activity_date else None,
            "price_value": 10.0 if price_date else None,
            "opposing_price": False,
            "signal_emitted": signal,
            "signal_stage": stage_name if signal else None,
            "signal_date": day if signal else None,
        }

    z_record = stage(
        0,
        "676965cde1ad793a7cbd0d77fdc68c0cd39c0e8ec09a74a7605cb116c8a3e3ae",
        "Z_CANDIDATE",
        "2024-01-03",
        origin=True,
    )
    boundary = {
        **identity,
        "category": "boundary",
        "event_id": "884236fa6553e9511be97b2b73887d53ef6e17bc7811a1b557e737be18634515",
        "event_type": "PUBLISHED_WINDOW_BOUNDARY",
        "listing_id": "__RUN__",
        "event_date": "2024-01-05",
        "window": "published",
        "ledger_index": 1,
        "reason": "WARMUP_TO_PUBLISHED",
        "details": {
            "published_start_date": "2024-01-05",
            "warmup_end_date": "2024-01-04",
            "open_chain_count": 1,
            "open_chains": [
                {
                    "chain_id": _CHAIN,
                    "listing_id": _LISTING,
                    "stage": "await_activity",
                    "origin_event_type": "Z_CANDIDATE",
                    "origin_date": "2024-01-03",
                    "z_date": "2024-01-03",
                    "activity_date": None,
                    "opposing_price": False,
                }
            ],
        },
    }
    activity_record = stage(
        2,
        "650bb894a4f8d9fa50389930a7aa7fe11d72c3b34b02ab87b0f5182950984a84",
        "ACTIVITY_ONSET",
        "2024-01-08",
        activity_date="2024-01-08",
        activity_lag=3,
    )
    price_record = stage(
        3,
        "cbe8155d00e37c102aab801f87f077dc6f950ca4f67eb21effd24e22924ac4d0",
        "PRICE_CONFIRMATION",
        "2024-01-10",
        activity_date="2024-01-08",
        price_date="2024-01-10",
        activity_lag=3,
        price_lag=2,
        signal=True,
    )
    terminal = {
        **identity,
        "category": "terminal",
        "event_id": "aa0c7101de20d77472789df8bdf222b0ff1fed68a326ea435ca8055aa0cf0299",
        "event_type": "PRICE_CONFIRMED",
        "chain_id": _CHAIN,
        "listing_id": _LISTING,
        "event_date": "2024-01-10",
        "window": "published",
        "ledger_index": 4,
        "reason": "terminal:PRICE_CONFIRMED",
        "terminal_status": "PRICE_CONFIRMED",
        "terminal_date": "2024-01-10",
        "opposing_price": False,
        "signal_emitted": False,
    }
    records = [z_record, boundary, activity_record, terminal, price_record]
    open_chain_snapshot = boundary["details"]["open_chains"]
    terminal_counts = {
        "PRICE_CONFIRMED": 1,
        "ACTIVITY_ONSET": 0,
        "Z_ENTRY": 0,
        "ACTIVITY_TIMEOUT": 0,
        "PRICE_TIMEOUT": 0,
        "OPPOSING_PRICE_EVENT": 0,
        "DATA_BLOCKED": 0,
    }
    chain = {
        **identity,
        "strategy_family": "zscore-activity-price",
        "event_id": _CHAIN,
        "chain_id": _CHAIN,
        "event_type": "STAGE_CHAIN",
        "listing_id": _LISTING,
        "event_date": "2024-01-03",
        "chain_origin": "Z_CANDIDATE",
        "z_date": "2024-01-03",
        "z_candidate_date": "2024-01-03",
        "z_value": 2.5,
        "activity_date": "2024-01-08",
        "activity_onset_date": "2024-01-08",
        "activity_value": 10.0,
        "activity_lag": 3,
        "price_confirmation_date": "2024-01-10",
        "price_value": 10.0,
        "price_lag": 2,
        "opposing_price": False,
        "same_day_activity_crossing": None,
        "same_day_price_crossing": None,
        "repeated_activity_crossing": False,
        "terminal_status": "PRICE_CONFIRMED",
        "terminal_date": "2024-01-10",
        "terminal_window": "published",
        "current_stage": "PRICE_CONFIRMED",
        "observed_through_date": "2024-01-17",
        "open_at_run_end": False,
        "opened_window": "warmup",
        "crossed_published_boundary": True,
        "signal_emitted": True,
        "signal_stage": "PRICE_CONFIRMATION",
        "signal_date": "2024-01-10",
        "stage_event_ids": [
            z_record["event_id"],
            activity_record["event_id"],
            price_record["event_id"],
        ],
        "terminal_event_ids": [terminal["event_id"]],
        "diagnostic_event_ids": [],
    }
    evidence: dict[str, object] = {
        "schema_version": "cpo-event-evidence-v1",
        "strategy_family": "zscore-activity-price",
        "strategy_run_id": _RUN_ID,
        "plugin_id": "zscore-activity-price",
        "plugin_version": "0.1.0",
        "arm": "ZAP",
        "params": params,
        "params_sha256": params_sha,
        "experiment_id": "exp-cpo-1",
        "variant_id": "var-cpo-1",
        "universe_manifest": manifest,
        "universe_dataset_id": None,
        "universe_membership_hash": universe.content_hash(),
        "universe_listing_ids": listing_ids,
        "cohort_window": {"start_date": "2024-01-02", "end_date": "2024-03-01"},
        "driven_window": {"start_date": "2023-12-01", "end_date": "2024-03-01"},
        "warmup_days": 10,
        "input_fingerprints": fingerprints,
        "research_plan_sha256": plan_sha,
        "identity_completeness": "COMPLETE",
        "source_product": "market.daily_bar_hfq",
        "exit_policy": "hold-to-end",
        "strategy_repo_commit_hash": "d" * 40,
        "plugin_artifact_sha256": "e" * 64,
        "contract_version": "2",
        "published_window_start_date": "2024-01-05",
        "last_decision_day": "2024-01-17",
        "boundary": {
            "begun": True,
            "published_start_date": "2024-01-05",
            "warmup_end_date": "2024-01-04",
            "open_chain_count": 1,
            "open_chains": open_chain_snapshot,
        },
        "events": [chain],
        "event_records": records,
        "diagnostics": [boundary],
        "refractory_records": [],
        "open_chains": [],
        "open_chain_records": [],
        "counts": {
            "chain_count": 1,
            "stage_event_count": 3,
            "terminal_event_count": 1,
            "diagnostic_event_count": 0,
            "suppressed_event_count": 0,
            "refractory_event_count": 0,
            "boundary_event_count": 1,
            "open_chain_count": 0,
            "open_chain_record_count": 0,
            "signal_emitted_count": 1,
            "terminal_counts": terminal_counts,
        },
        "terminal_counts": terminal_counts,
        "chain_count": 1,
        "stage_event_count": 3,
        "diagnostic_event_count": 0,
        "suppressed_event_count": 0,
        "open_chain_count": 0,
        "signal_emitted_count": 1,
        "ledger_sha256": "",
    }
    summary = {
        "thesis_state": {"event_evidence": evidence},
        "params_sha256": params_sha,
        "research_plan_sha256": plan_sha,
        "identity_completeness": "COMPLETE",
        "research_plan": plan,
    }
    run_row = {
        "strategy_run_id": _RUN_ID,
        "plugin_id": "zscore-activity-price",
        "plugin_version": "0.1.0",
        "summary": summary,
        "fingerprints": tuple(fingerprints),
        "run_params": params,
        "run_universe": manifest,
        "run_universe_dataset_id": None,
        "run_experiment_id": "exp-cpo-1",
        "run_variant_id": "var-cpo-1",
        "run_commit": "d" * 40,
        "run_artifact": "e" * 64,
        "run_contract": "2",
    }
    _seal_stage_evidence(evidence)
    return evidence, summary, run_row


def _validate_real_shape(evidence, summary, run_row):
    reader = PgSignalDatasetReader("postgresql://unused")
    return reader._validated_stage_evidence(
        strategy_run_id=run_row["strategy_run_id"],
        plugin_id=run_row["plugin_id"],
        plugin_version=run_row["plugin_version"],
        summary=summary,
        evidence=evidence,
        fingerprints=run_row["fingerprints"],
        run_params=run_row["run_params"],
        run_universe=run_row["run_universe"],
        run_universe_dataset_id=run_row["run_universe_dataset_id"],
        run_experiment_id=run_row["run_experiment_id"],
        run_variant_id=run_row["run_variant_id"],
        run_commit=run_row["run_commit"],
        run_artifact=run_row["run_artifact"],
        run_contract=run_row["run_contract"],
    )


def test_real_strategy_shaped_stage_evidence_is_accepted():
    evidence, summary, run_row = _stage_baseline()
    result = _validate_real_shape(evidence, summary, run_row)
    assert result.event_evidence["arm"] == "ZAP"
    assert result.universe_listing_ids == tuple(_IDS)
    assert result.event_evidence["counts"]["signal_emitted_count"] == 1


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda e: e["boundary"].update({"published_start_date": "2024-01-06"}),
            "boundary does not match",
        ),
        (
            lambda e: e.update({"diagnostics": []}),
            "diagnostics mirror mismatch",
        ),
        (
            lambda e: e["events"][0].update({"stage_event_ids": []}),
            "stage_event_ids mismatch",
        ),
        (
            lambda e: e["event_records"][0].update({"signal_emitted": True}),
            "signal",
        ),
        (
            lambda e: e.update(
                {"universe_listing_ids": list(reversed(e["universe_listing_ids"]))}
            ),
            "sorted and unique",
        ),
        (
            lambda e: e["event_records"][3].update({"terminal_status": "PRICE_TIMEOUT"}),
            "terminal",
        ),
    ],
)
def test_stage_evidence_fail_closed_mutations(mutate, message):
    evidence, summary, run_row = _stage_baseline()
    mutate(evidence)
    # Re-seal only outer digests so each mutation exercises its specific
    # semantic guard rather than the generic digest guard.
    _seal_stage_evidence(evidence)
    summary["thesis_state"]["event_evidence"] = evidence
    with pytest.raises(PreflightError, match=message):
        _validate_real_shape(evidence, summary, run_row)


def test_stage_evidence_digest_and_ledger_order_are_fail_closed():
    evidence, summary, run_row = _stage_baseline()
    evidence["event_records"][0]["reason"] = "tampered"
    with pytest.raises(PreflightError, match="ledger_sha256|digest mismatch"):
        _validate_real_shape(evidence, summary, run_row)

    evidence, summary, run_row = _stage_baseline()
    evidence["event_records"][2]["ledger_index"] = 9
    _seal_stage_evidence(evidence)
    with pytest.raises(PreflightError, match="contiguous from zero"):
        _validate_real_shape(evidence, summary, run_row)


def test_stage_evidence_open_chain_preserves_pending_state_and_rejects_fake_terminal():
    evidence, summary, run_row = _stage_baseline()
    # Build a second open chain and keep the existing terminal chain intact.
    records = evidence["event_records"]
    chains = evidence["events"]
    chain = copy.deepcopy(chains[0])
    chain_id = "open-chain-1"
    chain["chain_id"] = chain_id
    chain["event_id"] = chain_id
    chain["terminal_status"] = "PENDING_AT_RUN_END"
    chain["terminal_date"] = None
    chain["terminal_window"] = None
    chain["current_stage"] = "AWAITING_ACTIVITY_ONSET"
    chain["open_at_run_end"] = True
    chain["signal_emitted"] = False
    chain["signal_stage"] = None
    chain["signal_date"] = None
    chain["activity_date"] = None
    chain["activity_onset_date"] = None
    chain["activity_value"] = None
    chain["activity_lag"] = None
    chain["price_confirmation_date"] = None
    chain["price_value"] = None
    chain["price_lag"] = None
    chain["terminal_event_ids"] = []
    z = copy.deepcopy(records[0])
    z["chain_id"] = chain_id
    z["event_id"] = "open-z-event"
    z["event_type"] = "Z_CANDIDATE"
    z["stage"] = "Z_CANDIDATE"
    z["ledger_index"] = 5
    z["reason"] = "stage:Z_CANDIDATE"
    z["signal_emitted"] = False
    z["signal_stage"] = None
    z["signal_date"] = None
    z["is_chain_origin"] = True
    # Different listing and date to keep the open chain independent.
    z["listing_id"] = _IDS[1]
    z["event_date"] = "2024-01-16"
    z["window"] = "published"
    z["chain_origin_date"] = "2024-01-16"
    z["z_date"] = "2024-01-16"
    z["z_candidate_date"] = "2024-01-16"
    chain["listing_id"] = _IDS[1]
    chain["event_date"] = "2024-01-16"
    chain["z_date"] = "2024-01-16"
    chain["z_candidate_date"] = "2024-01-16"
    chain["opened_window"] = "published"
    chain["crossed_published_boundary"] = False
    chain["stage_event_ids"] = [z["event_id"]]
    open_record = copy.deepcopy(z)
    open_record.pop("ledger_index")
    open_record.update(
        {
            "category": "open_chain",
            "event_id": "open-chain-record",
            "event_type": "OPEN_CHAIN_AT_RUN_END",
            "stage": "AWAITING_ACTIVITY_ONSET",
            "reason": "RUN_END_OBSERVATION",
            "terminal_status": "PENDING_AT_RUN_END",
            "observed_through_date": "2024-01-17",
            "event_date": "2024-01-17",
            "window": "published",
            "details": {},
        }
    )
    # Keep origin stage ledger_index 5 and add open record without ledger index.
    records.append(z)
    records.append(open_record)
    chains.append(chain)
    evidence["open_chains"] = [chain]
    evidence["open_chain_records"] = [open_record]
    evidence["counts"].update(
        {
            "chain_count": 2,
            "stage_event_count": 4,
            "terminal_event_count": 1,
            "open_chain_count": 1,
            "open_chain_record_count": 1,
            "signal_emitted_count": 1,
        }
    )
    evidence.update(
        {
            "chain_count": 2,
            "stage_event_count": 4,
            "open_chain_count": 1,
            "signal_emitted_count": 1,
        }
    )
    _seal_stage_evidence(evidence)
    summary["thesis_state"]["event_evidence"] = evidence
    result = _validate_real_shape(evidence, summary, run_row)
    assert result.event_evidence["counts"]["open_chain_count"] == 1
    assert result.event_evidence["counts"]["terminal_counts"]["PRICE_CONFIRMED"] == 1


def test_stage_evidence_accepts_producer_ordered_diagnostic_mirrors():
    evidence, summary, run_row = _stage_baseline()
    records = evidence["event_records"]
    identity = {
        "strategy_run_id": _RUN_ID,
        "plugin_id": "zscore-activity-price",
        "plugin_version": "0.1.0",
        "arm": "ZAP",
        "params_sha256": evidence["params_sha256"],
        "experiment_id": "exp-cpo-1",
        "variant_id": "var-cpo-1",
        "universe_dataset_id": None,
        "universe_membership_hash": evidence["universe_membership_hash"],
        "input_fingerprints_sha256": _sha(evidence["input_fingerprints"]),
    }
    # Same day/listing, but ledger append order reverses event_id order. The
    # producer's diagnostics mirror follows event_records order, not ledger_index.
    diag_first = {
        **identity,
        "category": "diagnostic",
        "event_id": "a" * 64,
        "event_type": "PRICE_CROSSING_BEFORE_ONSET",
        "chain_id": None,
        "listing_id": _LISTING,
        "event_date": "2024-01-08",
        "window": "published",
        "ledger_index": 6,
        "reason": "diagnostic",
        "details": {},
    }
    diag_second = {
        **identity,
        "category": "diagnostic",
        "event_id": "f" * 64,
        "event_type": "SAME_DAY_ACTIVITY_CROSSING",
        "chain_id": None,
        "listing_id": _LISTING,
        "event_date": "2024-01-08",
        "window": "published",
        "ledger_index": 5,
        "reason": "diagnostic",
        "details": {},
    }
    # Insert in date/listing/event_id sorted order without renumbering the
    # existing chain ledger indices.
    boundary_index = next(
        index for index, record in enumerate(records)
        if record.get("category") == "boundary"
    )
    records[boundary_index + 1:boundary_index + 1] = [diag_first, diag_second]
    evidence["diagnostics"] = [
        record for record in records
        if record.get("category") in ("diagnostic", "suppressed", "boundary")
    ]
    evidence["diagnostic_event_count"] = 2
    evidence["counts"]["diagnostic_event_count"] = 2
    _seal_stage_evidence(evidence)
    summary["thesis_state"]["event_evidence"] = evidence
    result = _validate_real_shape(evidence, summary, run_row)
    assert len(result.event_evidence["diagnostics"]) == 3
