"""Plugin Artifact identity tests (Phase 4.2): a real build, a real digest.

The point of these tests is that ``plugin_artifact_sha256`` and
``strategy_repo_commit_hash`` are properties of something that exists: a wheel
built by this repository's own toolchain at a real commit. Caller-supplied
strings must never be able to claim VERIFIED identity.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION

from nooshare_core.strategy.contract.artifact import (
    REPO_ROOT,
    ArtifactError,
    build_plugin_artifact,
    repo_commit,
    resolve_run_identity,
    sha256_file,
    verify_plugin_artifact,
)


@pytest.fixture(scope="module")
def artifact(tmp_path_factory):
    """Build a real wheel once per module (offline; uses the repo's own uv build)."""
    out_dir = tmp_path_factory.mktemp("artifacts")
    return build_plugin_artifact(
        "sma-cross",
        "0.1.0",
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=out_dir,
        require_clean_tree=False,
    )


def test_build_produces_a_real_hashed_wheel(artifact) -> None:
    assert artifact.path.is_file()
    assert artifact.path.suffix == ".whl"
    assert len(artifact.sha256) == 64
    assert all(c in "0123456789abcdef" for c in artifact.sha256)
    # the digest is the file's digest, recomputed independently here
    assert sha256_file(artifact.path) == artifact.sha256


def test_commit_identity_matches_git_head(artifact) -> None:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert artifact.strategy_repo_commit_hash == head
    assert len(head) == 40
    # tree_clean reflects reality: a dirty checkout cannot claim verified identity
    _, clean = repo_commit(REPO_ROOT)
    assert artifact.tree_clean is clean
    assert artifact.identity_is_verifiable is clean


def test_verify_detects_a_wrong_digest(artifact) -> None:
    assert verify_plugin_artifact(artifact.path, artifact.sha256) == artifact.sha256
    with pytest.raises(ArtifactError, match="digest mismatch"):
        verify_plugin_artifact(artifact.path, "0" * 64)
    with pytest.raises(ArtifactError, match="not found"):
        verify_plugin_artifact(Path(str(artifact.path) + ".missing"), artifact.sha256)


def test_resolve_identity_only_verifies_real_artifacts(artifact) -> None:
    fields, verification = resolve_run_identity(artifact)
    assert fields["plugin_artifact_sha256"] == artifact.sha256
    assert fields["contract_version"] == PLUGIN_CONTRACT_VERSION
    assert verification == ("VERIFIED" if artifact.tree_clean else "UNVERIFIED")


def test_caller_supplied_strings_are_never_verified() -> None:
    fields, verification = resolve_run_identity(
        None,
        strategy_repo_commit_hash="a" * 40,
        plugin_artifact_sha256="b" * 64,
        contract_version="1",
    )
    assert verification == "UNVERIFIED"
    assert fields["plugin_artifact_sha256"] == "b" * 64


def test_missing_identity_is_rejected() -> None:
    with pytest.raises(ValueError, match="mandatory"):
        resolve_run_identity(None)
    with pytest.raises(ValueError, match="mandatory"):
        resolve_run_identity(
            None, strategy_repo_commit_hash="abc1234", plugin_artifact_sha256="", contract_version="1"
        )


def test_dirty_tree_artifact_is_never_verifiable(tmp_path: Path) -> None:
    """An artifact built from uncommitted source cannot claim verified identity."""
    from datetime import UTC, datetime

    from nooshare_core.strategy.contract.artifact import PluginArtifact

    dirty = PluginArtifact(
        plugin_id="sma-cross",
        plugin_version="0.1.0",
        path=tmp_path / "nooshare_strategy-0.1.0-py3-none-any.whl",
        sha256="a" * 64,
        strategy_repo_commit_hash="b" * 40,
        contract_version=PLUGIN_CONTRACT_VERSION,
        tree_clean=False,
        built_at=datetime.now(UTC),
    )
    assert dirty.identity_is_verifiable is False
    assert resolve_run_identity(dirty)[1] == "UNVERIFIED"


def test_require_clean_tree_refuses_a_dirty_checkout(monkeypatch, tmp_path: Path) -> None:
    """The build guard fails before producing an artifact it cannot attribute."""
    import nooshare_core.strategy.contract.artifact as artifact_module

    monkeypatch.setattr(
        artifact_module, "repo_commit", lambda root=None: ("c" * 40, False)
    )
    with pytest.raises(ArtifactError, match="uncommitted changes"):
        build_plugin_artifact(
            "sma-cross",
            "0.1.0",
            contract_version=PLUGIN_CONTRACT_VERSION,
            output_dir=tmp_path,
            require_clean_tree=True,
        )


def test_artifact_is_an_independent_plugin_wheel(artifact) -> None:
    """The Thesis artifact must not ship the whole nooshare_core wheel."""
    import json
    import zipfile

    with zipfile.ZipFile(artifact.path) as wheel:
        names = wheel.namelist()
        assert not [name for name in names if name.startswith("nooshare_core/")]
        assert "nooshare_plugin_sma_cross/plugin.py" in names
        assert "nooshare_plugin_sma_cross/params.py" in names
        dist_info = next(n.split("/")[0] for n in names if n.endswith(".dist-info/METADATA"))
        metadata = wheel.read(f"{dist_info}/METADATA").decode("utf-8")
        assert "Name: sma-cross" in metadata
        assert "Version: 0.1.0" in metadata
        assert f"X-NooShare-Entry-Point: {artifact.entry_point}" in metadata
        entry_points = wheel.read(f"{dist_info}/entry_points.txt").decode("utf-8")
        assert f"sma-cross = {artifact.entry_point}" in entry_points
        identity = json.loads(wheel.read(f"{dist_info}/plugin_identity.json"))
        assert identity["plugin_id"] == "sma-cross"
        assert identity["plugin_version"] == "0.1.0"
        assert identity["entry_point"] == artifact.entry_point
        assert identity["contract_version"] == PLUGIN_CONTRACT_VERSION
    assert artifact.entry_point == "nooshare_plugin_sma_cross.plugin:SmaCrossThesis"


def test_artifact_loads_from_wheel_with_module_origin_and_identity(artifact) -> None:
    """Entry-point module resolves from the pinned wheel, not the source tree."""
    import sys

    from nooshare_core.backtest.historical_runtime.models import StrategyRunRef
    from nooshare_core.backtest.historical_runtime.plugin_artifact import (
        load_pinned_plugin,
    )

    ref = StrategyRunRef(
        strategy_run_id="srun-artifact-test",
        schema_version="p0.v1",
        content_hash="c" * 64,
        plugin_artifact_hash=artifact.sha256,
        strategy_repo_commit=artifact.strategy_repo_commit_hash,
        contract_version=PLUGIN_CONTRACT_VERSION,
        plugin_id="sma-cross",
        plugin_version="0.1.0",
    )
    for name in [
        m for m in sys.modules
        if m == "nooshare_plugin_sma_cross" or m.startswith("nooshare_plugin_sma_cross.")
    ]:
        del sys.modules[name]
    try:
        loaded = load_pinned_plugin(
            artifact.path,
            ref,
            entry_point=artifact.entry_point,
            params={"short_window": 5, "long_window": 20},
            require_portfolio_aware=False,
        )
        assert loaded.plugin_id == "sma-cross"
        assert loaded.plugin_version == "0.1.0"
        assert loaded.wheel_name == "sma-cross"
        assert loaded.wheel_version == "0.1.0"
        assert loaded.entry_point == artifact.entry_point
        assert loaded.plugin.__class__.__module__.startswith("nooshare_plugin_sma_cross")
        module = sys.modules[loaded.plugin.__class__.__module__]
        assert str(artifact.path) in (module.__file__ or "")
    finally:
        for name in [
            m for m in sys.modules
            if m == "nooshare_plugin_sma_cross" or m.startswith("nooshare_plugin_sma_cross.")
        ]:
            del sys.modules[name]


def test_build_rejects_unknown_contract_version(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="unsupported plugin contract version"):
        build_plugin_artifact(
            "sma-cross",
            "0.1.0",
            contract_version="99",
            output_dir=tmp_path,
            require_clean_tree=False,
        )


def test_build_rejects_mismatched_plugin_version(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="implementation version"):
        build_plugin_artifact(
            "sma-cross",
            "9.9.9",
            contract_version=PLUGIN_CONTRACT_VERSION,
            output_dir=tmp_path,
            require_clean_tree=False,
        )
