"""Real Plugin Artifact identity: build it, hash it, verify it.

A StrategyRun's source identity is only meaningful if it points at something
real. This module builds an *independent* plugin wheel containing only the
selected thesis implementation behind a unique top-level plugin package
(``nooshare_plugin_<slug>``), the plugin identity metadata and its entry point.
It never ships the whole ``nooshare_core`` distribution as a Thesis artifact.

The built file is hashed, so ``plugin_artifact_sha256`` is a property of a real
artifact rather than a caller-supplied string. ``repo_commit`` reads the actual
git HEAD and refuses a dirty work tree when required.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from nooshare_core.backtest.historical_runtime.plugin import (
    ContractVersionError,
    check_contract_version,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
_PLUGIN_NAMESPACE = "nooshare_core.strategy.theses."


class ArtifactError(RuntimeError):
    """The artifact could not be built, is missing, or does not match its digest."""


@dataclass(frozen=True)
class PluginArtifact:
    """An immutable, content-addressed plugin build product."""

    plugin_id: str
    plugin_version: str
    path: Path
    sha256: str
    strategy_repo_commit_hash: str
    contract_version: str
    tree_clean: bool
    built_at: datetime
    entry_point: str = ""

    @property
    def identity_is_verifiable(self) -> bool:
        """True only when the digest comes from a build of committed source."""
        return self.tree_clean and len(self.sha256) == 64

    def identity_fields(self) -> dict[str, str]:
        """The three StrategyRun identity columns this artifact justifies."""
        return {
            "strategy_repo_commit_hash": self.strategy_repo_commit_hash,
            "plugin_artifact_sha256": self.sha256,
            "contract_version": self.contract_version,
        }


def _git(repo_root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def repo_commit(repo_root: Path | None = None) -> tuple[str, bool]:
    """Return ``(head_sha, tree_clean)`` for the repository."""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    head = _git(root, "rev-parse", "HEAD")
    status = _git(root, "status", "--porcelain")
    return head, status == ""


def sha256_file(path: Path) -> str:
    """SHA-256 of a file's bytes, streamed."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name)


def _rewrite_plugin_source(source: str, *, source_package: str, target_package: str) -> str:
    source = source.replace(
        f"{_PLUGIN_NAMESPACE}{source_package}.", f"{target_package}."
    )
    source = source.replace(
        f"from {_PLUGIN_NAMESPACE}{source_package} import",
        f"from {target_package} import",
    )
    source = source.replace(
        f"import {_PLUGIN_NAMESPACE}{source_package}",
        f"import {target_package}",
    )
    return source


def _plugin_mapping(plugin_id: str, plugin_version: str):
    from nooshare_core.strategy.theses import catalog as thesis_catalog

    try:
        spec = thesis_catalog.resolve(plugin_id)
    except ValueError as exc:
        raise ArtifactError(str(exc)) from exc
    if spec.plugin_version != plugin_version:
        raise ArtifactError(
            f"plugin {plugin_id!r} implementation version is {spec.plugin_version!r}, "
            f"not {plugin_version!r}"
        )
    factory = spec.factory
    module_name = getattr(factory, "__module__", "")
    if not module_name.startswith(_PLUGIN_NAMESPACE):
        raise ArtifactError(
            f"plugin {plugin_id!r} implementation is not a Strategy thesis module: {module_name!r}"
        )
    remainder = module_name[len(_PLUGIN_NAMESPACE):]
    package, _, submodule = remainder.partition(".")
    if not package:
        raise ArtifactError(f"plugin {plugin_id!r} has no source package")
    slug = plugin_id.lower().replace("-", "_")
    if not slug.isidentifier():
        raise ArtifactError(f"plugin id {plugin_id!r} cannot be packaged as a module")
    target_package = f"nooshare_plugin_{slug}"
    entry_module = (
        f"{target_package}.{submodule}" if submodule else target_package
    )
    entry_point = f"{entry_module}:{factory.__name__}"
    package_dir = Path(__file__).resolve().parents[1] / "theses" / package
    if not package_dir.is_dir():
        raise ArtifactError(
            f"plugin {plugin_id!r} source package does not exist: {package_dir}"
        )
    return spec, package, target_package, entry_point, package_dir


def _zip_write(archive: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    archive.writestr(info, data)


def build_plugin_artifact(
    plugin_id: str,
    plugin_version: str,
    *,
    contract_version: str,
    repo_root: Path | None = None,
    output_dir: Path | None = None,
    require_clean_tree: bool = True,
) -> PluginArtifact:
    """Build an independent plugin wheel and hash the produced file."""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    commit, clean = repo_commit(root)
    if require_clean_tree and not clean:
        raise ArtifactError(
            f"{root} has uncommitted changes; commit them before building an "
            "artifact whose identity is supposed to identify the source"
        )
    try:
        check_contract_version(contract_version, require_portfolio_aware=False)
    except ContractVersionError as exc:
        raise ArtifactError(f"unsupported plugin contract version: {exc}") from exc

    spec, source_package, target_package, entry_point, package_dir = _plugin_mapping(
        plugin_id, plugin_version
    )
    built_at = datetime.now(UTC)
    out_dir = Path(output_dir) if output_dir is not None else root / ".runtime" / "artifacts"
    out_dir.mkdir(parents=True, exist_ok=True)
    dist_name = _normalize_dist_name(plugin_id)
    dist_info = f"{dist_name}-{plugin_version}.dist-info"
    wheel = out_dir / f"{dist_name}-{plugin_version}-py3-none-any.whl"

    files: dict[str, bytes] = {}
    for source_file in sorted(package_dir.rglob("*.py")):
        relative = source_file.relative_to(package_dir)
        if "__pycache__" in relative.parts:
            continue
        text = _rewrite_plugin_source(
            source_file.read_text(encoding="utf-8"),
            source_package=source_package,
            target_package=target_package,
        )
        files[f"{target_package}/{relative.as_posix()}"] = text.encode("utf-8")
    if f"{target_package}/__init__.py" not in files:
        files[f"{target_package}/__init__.py"] = b""

    identity_payload = {
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "contract_version": contract_version,
        "entry_point": entry_point,
        "source_commit": commit,
        "tree_clean": clean,
        "module_name": target_package,
        "source_module": spec.factory.__module__,
        "factory": spec.factory.__name__,
    }
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {plugin_id}\n"
        f"Version: {plugin_version}\n"
        f"Summary: NooShare Strategy Plugin {plugin_id} {plugin_version}\n"
        "Requires-Python: >=3.12\n"
        f"X-NooShare-Plugin-Id: {plugin_id}\n"
        f"X-NooShare-Plugin-Version: {plugin_version}\n"
        f"X-NooShare-Contract-Version: {contract_version}\n"
        f"X-NooShare-Entry-Point: {entry_point}\n"
        f"X-NooShare-Source-Commit: {commit}\n\n"
    )
    files[f"{dist_info}/METADATA"] = metadata.encode("utf-8")
    files[f"{dist_info}/WHEEL"] = (
        "Wheel-Version: 1.0\n"
        "Generator: nooshare-strategy-plugin-builder\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    files[f"{dist_info}/entry_points.txt"] = (
        "[nooshare.plugins]\n"
        f"{plugin_id} = {entry_point}\n"
    ).encode("utf-8")
    files[f"{dist_info}/plugin_identity.json"] = (
        json.dumps(identity_payload, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")

    record_lines: list[str] = []
    for name in sorted(files):
        digest = base64.urlsafe_b64encode(hashlib.sha256(files[name]).digest()).rstrip(b"=")
        record_lines.append(f"{name},sha256={digest.decode('ascii')},{len(files[name])}")
    record_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(record_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(wheel, "w") as archive:
        for name in sorted(files):
            _zip_write(archive, name, files[name])

    return PluginArtifact(
        plugin_id=plugin_id,
        plugin_version=plugin_version,
        path=wheel,
        sha256=sha256_file(wheel),
        strategy_repo_commit_hash=commit,
        contract_version=contract_version,
        tree_clean=clean,
        built_at=built_at,
        entry_point=entry_point,
    )


def verify_plugin_artifact(path: Path | str, expected_sha256: str) -> str:
    """Re-hash an artifact file and compare it with the recorded digest."""
    artifact = Path(path)
    if not artifact.is_file():
        raise ArtifactError(f"plugin artifact not found: {artifact}")
    actual = sha256_file(artifact)
    if actual != expected_sha256:
        raise ArtifactError(
            f"plugin artifact digest mismatch for {artifact.name}: "
            f"recorded={expected_sha256[:12]} actual={actual[:12]}"
        )
    return actual


def resolve_run_identity(
    artifact: PluginArtifact | None = None,
    *,
    strategy_repo_commit_hash: str | None = None,
    plugin_artifact_sha256: str | None = None,
    contract_version: str | None = None,
) -> tuple[dict[str, str], str]:
    """Decide the StrategyRun identity fields and their verification status."""
    if artifact is not None:
        verification = "VERIFIED" if artifact.identity_is_verifiable else "UNVERIFIED"
        return artifact.identity_fields(), verification

    if not (strategy_repo_commit_hash and plugin_artifact_sha256 and contract_version):
        raise ValueError(
            "StrategyRun identity is mandatory: pass a built PluginArtifact, or all "
            "of strategy_repo_commit_hash / plugin_artifact_sha256 / contract_version"
        )
    return (
        {
            "strategy_repo_commit_hash": strategy_repo_commit_hash,
            "plugin_artifact_sha256": plugin_artifact_sha256,
            "contract_version": contract_version,
        },
        "UNVERIFIED",
    )


__all__ = [
    "ArtifactError",
    "PluginArtifact",
    "build_plugin_artifact",
    "repo_commit",
    "resolve_run_identity",
    "sha256_file",
    "verify_plugin_artifact",
]
