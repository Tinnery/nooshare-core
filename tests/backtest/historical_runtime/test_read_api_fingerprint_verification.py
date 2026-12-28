"""``get_run_manifest_verified`` verifies fingerprint CONTENT, not just shape.

A fingerprint is five fields; re-serializing it proves only that the five
fields are serializable. These tests pin the stronger contract: each fingerprint
is mapped to the Evidence Item holding the bars it covered, the content hash is
recomputed from those frozen rows, and the result is reported per fingerprint —
including the honest historical state for manifests that predate the bundle.
The PostgreSQL read is replaced with an in-memory dict; the real persistence
path is exercised by ``tests/integration/test_read_api.py`` on a disposable DB.
"""

from __future__ import annotations

import copy
import json
from decimal import Decimal

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.historical_runtime import read_api
from nooshare_core.backtest.historical_runtime.evidence_bundle import (
    EvidenceItem,
    EvidenceItemName,
    InputEvidenceBundle,
)
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.manifest import Replayability
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import B0_END, B0_LISTING, B0_START, build_dual_series_fixture
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

SRUN = "srun-fp"


def _dataset() -> SignalDataset:
    return SignalDataset.of(
        [Signal(SRUN, B0_LISTING, B0_START, SignalAction.ENTRY)], strategy_run_id=SRUN
    )


def _published_manifest_dict() -> dict:
    """What ``get_run_manifest`` returns for a fully replayable signal-only run."""
    dataset = _dataset()
    runner = FixtureCanonicalPortfolioRunner(
        clock=build_dual_series_fixture().research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=Decimal("100000"),
        backtest_run_id="bt-fp",
        config=KernelExecutionConfig(
            allocation=FixedSharesAllocation(100),
            cost_model=CostModel(0.0, 0.0, 0.0, 0.0),
            listing_identities={B0_LISTING: ListingIdentity(B0_LISTING, "sh", "688001")},
        ),
        raw_execution_clock=build_dual_series_fixture().execution_clock(),
    )
    manifest = runner.run(dataset, B0_START, B0_END, None)
    assert manifest.replayability == Replayability.FULL
    # Persisted form: the manifest document (JSONB) and the fingerprint array
    # are separate columns, exactly as ``publish_run`` writes them.
    return {
        "manifest": json.loads(manifest.to_json()),
        "input_fingerprints": json.loads(
            json.dumps([fp.to_dict() for fp in manifest.input_fingerprints])
        ),
        "execution_engine": manifest.execution_engine,
        "execution_semantics": manifest.execution_semantics,
        "fill_policy": manifest.fill_policy,
        "result_content_hash": None,
        "finished_at": None,
        "published_at": None,
    }


def _verify(monkeypatch, raw: dict | None):
    monkeypatch.setattr(read_api, "get_run_manifest", lambda db_url, run_id: raw)
    return read_api.get_run_manifest_verified("postgresql://unused.invalid/x", "bt-fp")


def test_every_fingerprint_is_recomputed_from_frozen_evidence(monkeypatch) -> None:
    raw, issues = _verify(monkeypatch, _published_manifest_dict())
    assert issues == []
    assert raw["fingerprints_content_verified"] is True
    statuses = [entry["status"] for entry in raw["fingerprint_verification"]]
    assert statuses == ["content_verified", "content_verified"]  # execution, research
    assert {entry["evidence_item"] for entry in raw["fingerprint_verification"]} == {
        "execution_bars_raw",
        "research_bars_hfq",
    }
    for entry in raw["fingerprint_verification"]:
        fp = raw["input_fingerprints"][entry["index"]]
        assert entry["recomputed_content_hash"] == fp["content_hash"]
        assert entry["recomputed_row_count"] == fp["row_count"]


def test_forged_fingerprint_with_a_valid_shape_but_wrong_hash_is_reported(monkeypatch) -> None:
    raw_doc = _published_manifest_dict()
    # Well-formed five fields; only the content hash is wrong.
    raw_doc["input_fingerprints"][0]["content_hash"] = "f" * 64
    raw, issues = _verify(monkeypatch, raw_doc)
    assert raw["fingerprints_content_verified"] is False
    entry = raw["fingerprint_verification"][0]
    assert entry["status"] == "content_mismatch"
    assert entry["recomputed_content_hash"] != "f" * 64
    assert {
        "issue": "fingerprint_content_mismatch",
        "index": 0,
        "fingerprint_content_hash": "f" * 64,
    }.items() <= issues[0].items()
    assert issues[0]["evidence_content_hash"] == entry["recomputed_content_hash"]
    # The other fingerprint is untouched and still verifies.
    assert raw["fingerprint_verification"][1]["status"] == "content_verified"


def test_row_count_mismatch_is_an_issue_even_when_the_hash_matches(monkeypatch) -> None:
    raw_doc = _published_manifest_dict()
    raw_doc["input_fingerprints"][1]["row_count"] += 7
    raw, issues = _verify(monkeypatch, raw_doc)
    assert raw["fingerprints_content_verified"] is False
    assert issues[0]["issue"] == "fingerprint_row_count_mismatch"
    assert raw["fingerprint_verification"][1]["status"] == "content_mismatch"


def test_manifest_without_a_bundle_is_structurally_valid_but_not_verified(monkeypatch) -> None:
    raw_doc = _published_manifest_dict()
    raw_doc["manifest"]["input_evidence_bundle"] = None
    raw, issues = _verify(monkeypatch, raw_doc)
    # Historical state: nothing to compare against, so nothing is claimed.
    assert issues == []
    assert raw["fingerprints_content_verified"] is False
    assert {entry["status"] for entry in raw["fingerprint_verification"]} == {
        "structurally_valid_content_unverified"
    }


def test_evidence_that_should_hold_the_content_but_does_not_is_an_issue(monkeypatch) -> None:
    raw_doc = _published_manifest_dict()
    # The bundle claims FULL but its research rows were replaced by a digest-only
    # reference: the research fingerprint can no longer be checked.
    bundle = InputEvidenceBundle.from_dict(raw_doc["manifest"]["input_evidence_bundle"])
    research = bundle.item(EvidenceItemName.RESEARCH_BARS)
    assert research is not None
    stripped = bundle.with_item(
        EvidenceItem.reference_only(
            EvidenceItemName.RESEARCH_BARS,
            source_ref=research.source_ref,
            schema_version=research.schema_version,
            content_sha256=research.content_sha256,
            row_count=research.row_count,
            date_range=research.date_range,
        )
    )
    raw_doc["manifest"]["input_evidence_bundle"] = stripped.to_dict()
    raw, issues = _verify(monkeypatch, raw_doc)
    assert raw["fingerprints_content_verified"] is False
    assert issues == [
        {
            "issue": "fingerprint_content_unavailable",
            "index": 1,
            "source_product": raw_doc["input_fingerprints"][1]["source_product"],
        }
    ]
    assert raw["fingerprint_verification"][1]["status"] == "content_unavailable"


def test_ambiguous_mapping_is_reported_not_guessed(monkeypatch) -> None:
    raw_doc = copy.deepcopy(_published_manifest_dict())
    doc = raw_doc["manifest"]
    # Both seals name the same source product: the fingerprint cannot be tied to
    # one item on that basis alone.
    doc["input_provenance"]["research"] = dict(doc["input_provenance"]["execution"])
    doc["input_evidence_bundle"]["items"] = [
        item
        for item in doc["input_evidence_bundle"]["items"]
        if item["name"] in {"execution_bars_raw", "research_bars_hfq"}
    ]
    for item in doc["input_evidence_bundle"]["items"]:
        item["schema_version"] = doc["input_provenance"]["execution"]["source_product"]
    for fp in raw_doc["input_fingerprints"]:
        fp["source_product"] = doc["input_provenance"]["execution"]["source_product"]
    raw, issues = _verify(monkeypatch, raw_doc)
    assert raw["fingerprints_content_verified"] is False
    assert issues and {i["issue"] for i in issues} == {"fingerprint_mapping_ambiguous"}
    assert all(e["status"] == "mapping_ambiguous" for e in raw["fingerprint_verification"])


def test_reconstruction_failure_is_still_an_issue(monkeypatch) -> None:
    raw_doc = _published_manifest_dict()
    raw_doc["input_fingerprints"][0] = {"source_product": "x", "listing_id": "y"}
    raw, issues = _verify(monkeypatch, raw_doc)
    assert issues[0]["issue"] == "fingerprint_reconstruction_failed"
    assert raw["fingerprints_content_verified"] is False


def test_missing_manifest(monkeypatch) -> None:
    raw, issues = _verify(monkeypatch, None)
    assert raw is None and issues[0]["issue"] == "manifest_not_found"
