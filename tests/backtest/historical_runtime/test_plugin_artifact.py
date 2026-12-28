"""Pinned Plugin Artifact Preflight: verify before the Host executes Strategy code.

A wheel is built with ``zipfile`` in ``tmp_path`` (no ``uv build``, no network)
so every refusal path is exercised against a real archive format.
"""

from __future__ import annotations

import hashlib
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from nooshare_core.backtest.historical_runtime.evidence_bundle import content_digest
from nooshare_core.backtest.historical_runtime.manifest import Replayability, RunManifest
from nooshare_core.backtest.historical_runtime.models import (
    StrategyRunRef,
)
from nooshare_core.backtest.historical_runtime.plugin_artifact import (
    ArtifactPreflightError,
    load_pinned_plugin,
    recover_plugin_artifact,
    sha256_file,
)
from nooshare_core.backtest.tasks.run_portfolio_backtest import attach_plugin_artifact_evidence
from tests.backtest.builders.plugin_wheel import build_wheel

PACKAGE = "plugin_fixture"
DIST = "plugin_fixture-0.1.0.dist-info"

PORTFOLIO_AWARE_SOURCE = '''
from nooshare_core.backtest.historical_runtime.models import IntentType, TradeIntent


class FixtureThesis:
    PLUGIN_ID = "fixture-thesis"
    PLUGIN_VERSION = "0.1.0"

    def __init__(self, strategy_run_id, params):
        self.strategy_run_id = strategy_run_id
        self.params = dict(params)

    def plugin_id(self):
        return self.PLUGIN_ID

    def plugin_version(self):
        return self.PLUGIN_VERSION

    def generate_signals(self, context):
        return []

    def manage_positions(self, context, portfolio_snapshot):
        return [TradeIntent(IntentType.HOLD, "000001.SZ", self.params.get("why", "none"))]
'''

SIGNAL_ONLY_SOURCE = PORTFOLIO_AWARE_SOURCE.split("    def manage_positions")[0]

INSTANCE_SOURCE = '''
from nooshare_core.backtest.historical_runtime.models import IntentType, TradeIntent


class _Instance:
    def plugin_id(self):
        return "fixture-thesis"

    def plugin_version(self):
        return "0.1.0"

    def generate_signals(self, context):
        return []

    def manage_positions(self, context, portfolio_snapshot):
        return []


PLUGIN = _Instance()
'''

WRONG_SIGNATURE_SOURCE = '''
class FixtureThesis:
    def __init__(self, params):
        self.params = params
'''


def _run(wheel: Path, **overrides) -> StrategyRunRef:
    fields = dict(
        strategy_run_id="srun-art",
        schema_version="p0.v1",
        content_hash="c" * 64,
        plugin_artifact_hash=sha256_file(wheel),
        strategy_repo_commit="b" * 40,
        contract_version="3",
        plugin_id="fixture-thesis",
        plugin_version="0.1.0",
    )
    fields.update(overrides)
    return StrategyRunRef(**fields)


@pytest.fixture(autouse=True)
def _isolate_imports():
    """Each test builds its own wheel path; the loader refuses a module that
    was imported from another artifact, so purge the fixture package between
    tests (production never loads two artifacts of one package in a process)."""
    import sys

    for name in [m for m in sys.modules if m == PACKAGE or m.startswith(PACKAGE + ".")]:
        del sys.modules[name]
    yield
    for name in [m for m in sys.modules if m == PACKAGE or m.startswith(PACKAGE + ".")]:
        del sys.modules[name]
    import zipimport

    zipimport._zip_directory_cache.clear()  # type: ignore[attr-defined]


@pytest.fixture
def wheel(tmp_path: Path) -> Path:
    return build_wheel(tmp_path / "art", PORTFOLIO_AWARE_SOURCE)


def test_loads_factory_with_strategy_run_identity_and_params(wheel: Path) -> None:
    loaded = load_pinned_plugin(
        wheel, _run(wheel), entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        params={"why": "fixture"},
    )
    assert loaded.portfolio_aware
    assert loaded.plugin_id == "fixture-thesis"
    assert loaded.plugin_version == "0.1.0"
    assert loaded.contract_version == "3"
    assert loaded.artifact_sha256 == sha256_file(wheel)
    assert loaded.wheel_name == "plugin_fixture" and loaded.wheel_version == "0.1.0"
    # Built with the StrategyRun's own id and params.
    assert loaded.plugin.strategy_run_id == "srun-art"
    assert loaded.plugin.params == {"why": "fixture"}
    assert loaded.identity()["verification"] == "VERIFIED"


def test_loads_plugin_instance_entry_point(tmp_path: Path) -> None:
    wheel = build_wheel(tmp_path / "inst", INSTANCE_SOURCE)
    loaded = load_pinned_plugin(wheel, _run(wheel), entry_point=f"{PACKAGE}.thesis:PLUGIN")
    assert loaded.portfolio_aware


# --- every unverifiable condition is a refusal ------------------------------


def test_digest_mismatch_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="digest mismatch"):
        load_pinned_plugin(
            wheel, _run(wheel, plugin_artifact_hash="0" * 64),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_missing_pinned_digest_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="no plugin_artifact_sha256"):
        load_pinned_plugin(
            wheel, _run(wheel, plugin_artifact_hash=None),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_missing_contract_version_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="no plugin contract_version"):
        load_pinned_plugin(
            wheel, _run(wheel, contract_version=None),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_v2_contract_cannot_drive_portfolio_aware_run(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="predates manage_positions"):
        load_pinned_plugin(
            wheel, _run(wheel, contract_version="2"),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_newer_contract_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="not supported"):
        load_pinned_plugin(
            wheel, _run(wheel, contract_version="9"),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_file_modified_after_digest_recorded_is_refused(tmp_path: Path) -> None:
    wheel = build_wheel(tmp_path / "tampered", PORTFOLIO_AWARE_SOURCE)
    recorded = sha256_file(wheel)
    with zipfile.ZipFile(wheel, "a") as archive:  # same path, different bytes
        archive.writestr("extra.txt", "x")
    assert sha256_file(wheel) != recorded
    with pytest.raises(ArtifactPreflightError, match="digest mismatch"):
        load_pinned_plugin(
            wheel, _run(wheel, plugin_artifact_hash=recorded),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_not_a_wheel_is_refused(tmp_path: Path) -> None:
    bogus = tmp_path / "bogus.whl"
    bogus.write_bytes(b"not a zip")
    with pytest.raises(ArtifactPreflightError, match="not a wheel"):
        load_pinned_plugin(bogus, _run(bogus), entry_point=f"{PACKAGE}.thesis:FixtureThesis")


def test_wheel_without_the_module_is_refused(tmp_path: Path) -> None:
    wheel = build_wheel(tmp_path / "nomod", "", include_module=False)
    with pytest.raises(ArtifactPreflightError, match="does not contain module"):
        load_pinned_plugin(wheel, _run(wheel), entry_point=f"{PACKAGE}.thesis:FixtureThesis")


def test_malformed_entry_point_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="must be"):
        load_pinned_plugin(wheel, _run(wheel), entry_point="no-colon")


def test_factory_signature_is_checked_not_guessed(tmp_path: Path) -> None:
    wheel = build_wheel(tmp_path / "sig", WRONG_SIGNATURE_SOURCE)
    with pytest.raises(ArtifactPreflightError, match=r"must accept \(strategy_run_id, params\)"):
        load_pinned_plugin(wheel, _run(wheel), entry_point=f"{PACKAGE}.thesis:FixtureThesis")


def test_plugin_id_mismatch_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="plugin_id mismatch"):
        load_pinned_plugin(
            wheel, _run(wheel, plugin_id="other-thesis"),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_plugin_version_mismatch_is_refused(wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="plugin_version mismatch"):
        load_pinned_plugin(
            wheel, _run(wheel, plugin_version="0.2.0"),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


def test_signal_only_artifact_is_refused_for_portfolio_aware_run(tmp_path: Path) -> None:
    wheel = build_wheel(tmp_path / "sigonly", SIGNAL_ONLY_SOURCE)
    with pytest.raises(ArtifactPreflightError, match="does not implement manage_positions"):
        load_pinned_plugin(wheel, _run(wheel), entry_point=f"{PACKAGE}.thesis:FixtureThesis")


def test_missing_artifact_file_is_refused(tmp_path: Path, wheel: Path) -> None:
    with pytest.raises(ArtifactPreflightError, match="not found"):
        load_pinned_plugin(
            tmp_path / "absent.whl", _run(wheel),
            entry_point=f"{PACKAGE}.thesis:FixtureThesis",
        )


# --- the verified bytes become replay evidence --------------------------------


def _pinned_ref(ref: StrategyRunRef, **changes) -> StrategyRunRef:
    from dataclasses import replace

    return replace(ref, **changes)


def _plugin_driven_manifest(run_id: str, ref: StrategyRunRef) -> RunManifest:
    """A manifest whose runner froze a plugin-driven bundle (ref + params).

    The StrategyRun reference item carries whatever ``ref`` pins, so a test can
    build a bundle whose pinned digest is not the artifact's.
    """
    from datetime import date
    from decimal import Decimal

    from nooshare_core.backtest.historical_runtime.evidence_bundle import (
        EvidenceItem,
        EvidenceItemName,
        InputEvidenceBundle,
        canonical_json,
        canonicalize,
        content_digest,
    )

    params = {"exit_on": "2024-01-05"}
    bundle = InputEvidenceBundle(
        items=(
            EvidenceItem.embed(
                EvidenceItemName.STRATEGY_RUN_REF,
                source_ref="strategy_lab.strategy_run",
                schema_version=ref.schema_version,
                rows=[canonicalize(ref)],
            ),
            EvidenceItem.embed(
                EvidenceItemName.STRATEGY_RUN_PARAMS,
                source_ref="strategy_lab.strategy_run.params",
                schema_version="canonical-json/1",
                rows=[{"params": params, "params_sha256": content_digest(canonical_json(params))}],
            ),
        ),
        plugin_driven=True,
    )
    manifest = RunManifest(
        backtest_run_id=run_id,
        strategy_run_ref=ref,
        listing_id="000001.SZ",
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 8),
        initial_cash=Decimal("100000"),
    )
    manifest.input_evidence_bundle = bundle.to_dict()
    manifest.replayability = bundle.replayability()
    return manifest


def test_attaching_artifact_bytes_makes_only_the_artifact_recoverable(wheel: Path) -> None:
    ref = _run(wheel)
    loaded = load_pinned_plugin(wheel, ref, entry_point=f"{PACKAGE}.thesis:FixtureThesis")
    manifest = _plugin_driven_manifest("bt-attach", ref)
    assert "plugin_artifact: absent" in manifest.input_evidence_bundle["limitations"]
    attach_plugin_artifact_evidence(manifest, loaded)
    # Nothing else is frozen on this bare manifest: still LIMITED, now because
    # of the other inputs rather than the artifact or the params.
    assert manifest.replayability == Replayability.LIMITED
    limitations = manifest.input_evidence_bundle["limitations"]
    assert "plugin_artifact" not in limitations
    assert "strategy_run_params" not in limitations
    raw, row = recover_plugin_artifact(manifest.input_evidence_bundle)
    assert hashlib.sha256(raw).hexdigest() == sha256_file(wheel) == row["wheel_sha256"]
    assert zipfile.is_zipfile(wheel)  # the recovered bytes are the real wheel
    assert row["entry_point"] == f"{PACKAGE}.thesis:FixtureThesis"
    # The live StrategyRun reference agrees with the one frozen in the bundle.
    raw_again, _ = recover_plugin_artifact(manifest.input_evidence_bundle, strategy_run_ref=ref)
    assert raw_again == raw


def test_attach_refuses_a_run_the_plugin_did_not_drive(wheel: Path) -> None:
    ref = _run(wheel)
    loaded = load_pinned_plugin(wheel, ref, entry_point=f"{PACKAGE}.thesis:FixtureThesis")
    manifest = RunManifest(
        backtest_run_id="bt-not-driven", strategy_run_ref=ref, listing_id=None,
        start_date=__import__("datetime").date(2024, 1, 2),
        end_date=__import__("datetime").date(2024, 1, 8), initial_cash=Decimal("100000"),
    )
    with pytest.raises(ArtifactPreflightError, match="did not drive"):
        attach_plugin_artifact_evidence(manifest, loaded)


def test_recover_refuses_tampered_artifact_evidence(wheel: Path) -> None:
    ref = _run(wheel)
    loaded = load_pinned_plugin(wheel, ref, entry_point=f"{PACKAGE}.thesis:FixtureThesis")
    manifest = _plugin_driven_manifest("bt-tamper", ref)
    attach_plugin_artifact_evidence(manifest, loaded)
    bundle = manifest.input_evidence_bundle
    for item in bundle["items"]:
        if item["name"] == "plugin_artifact":
            item["content"] = item["content"].replace("wheel_bytes_b64", "wheel_bytes_b64_x")
    with pytest.raises(ArtifactPreflightError, match="not recoverable"):
        recover_plugin_artifact(bundle)


def test_recover_refuses_a_self_consistent_artifact_the_strategy_run_did_not_pin(
    wheel: Path, tmp_path: Path
) -> None:
    """Every digest inside the item agrees — but it is not the pinned wheel.

    A second wheel (same plugin identity, one different byte) is loaded against
    its own StrategyRun reference and attached to a bundle whose StrategyRun
    reference pins the FIRST wheel. The item's content digest, its
    ``wheel_sha256`` and its bytes all match each other, so an item-only check
    would accept it; only the pinned hash ties bytes to the run that executed.
    """
    other_source = PORTFOLIO_AWARE_SOURCE.replace(
        "        return []\n", "        return []  # build B\n"
    )
    assert other_source != PORTFOLIO_AWARE_SOURCE
    other_wheel = build_wheel(tmp_path / "other", other_source, name=PACKAGE)
    assert sha256_file(other_wheel) != sha256_file(wheel)

    pinned = _run(wheel)  # the StrategyRun pins the first wheel
    loaded_other = load_pinned_plugin(
        other_wheel,
        _pinned_ref(pinned, plugin_artifact_hash=sha256_file(other_wheel)),
        entry_point=f"{PACKAGE}.thesis:FixtureThesis",
    )
    manifest = _plugin_driven_manifest("bt-wrong-pin", pinned)
    attach_plugin_artifact_evidence(manifest, loaded_other)
    bundle = manifest.input_evidence_bundle
    item = next(i for i in bundle["items"] if i["name"] == "plugin_artifact")
    # Internally consistent: the item's recorded wheel digest IS its bytes' digest.
    assert item["content_sha256"] == content_digest(item_content_text(item))
    with pytest.raises(ArtifactPreflightError, match="not the one the StrategyRun pinned"):
        recover_plugin_artifact(bundle)
    # A caller holding the live reference sees the disagreement spelled out too.
    with pytest.raises(ArtifactPreflightError):
        recover_plugin_artifact(bundle, strategy_run_ref=pinned)


def item_content_text(item: dict) -> str:
    from nooshare_core.backtest.historical_runtime.evidence_bundle import EvidenceItem

    return EvidenceItem.from_dict(item).canonical_text()


def test_recover_refuses_when_the_pinned_hash_cannot_be_read(wheel: Path) -> None:
    ref = _run(wheel)
    loaded = load_pinned_plugin(wheel, ref, entry_point=f"{PACKAGE}.thesis:FixtureThesis")
    manifest = _plugin_driven_manifest("bt-no-ref", ref)
    attach_plugin_artifact_evidence(manifest, loaded)
    bundle = manifest.input_evidence_bundle
    bundle["items"] = [i for i in bundle["items"] if i["name"] != "strategy_run_ref"]
    with pytest.raises(ArtifactPreflightError, match="not recoverable"):
        recover_plugin_artifact(bundle)
    # A reference that pins no digest is equally unusable.
    manifest = _plugin_driven_manifest("bt-no-digest", _pinned_ref(ref, plugin_artifact_hash=None))
    attach_plugin_artifact_evidence(manifest, loaded)
    with pytest.raises(ArtifactPreflightError, match="no plugin_artifact_hash"):
        recover_plugin_artifact(manifest.input_evidence_bundle)
