"""Pinned Plugin Artifact: verify, load, and Preflight it before a run uses it.

A Portfolio Backtest that calls ``manage_positions`` is executing Strategy code
inside the Host's position life cycle. That is only legitimate when the code is
the *pinned* artifact the StrategyRun names, so loading is a Preflight with
explicit refusals — never a best-effort import:

  1. the file's SHA-256 must equal ``strategy_run.plugin_artifact_sha256``;
  2. the file must be a wheel (``*.dist-info/METADATA``) that contains the
     entry point's module;
  3. the entry point resolves to a Plugin instance, or to a factory whose
     signature is ``(strategy_run_id, params)`` — the Thesis constructor shape
     Strategy's catalog already uses — which is then called with the
     StrategyRun's own id and params;
  4. the loaded object's ``plugin_id()`` / ``plugin_version()`` must equal the
     StrategyRun's ``plugin_id`` / ``plugin_version``;
  5. the StrategyRun's ``contract_version`` must be one this Host knows and,
     for a portfolio-aware run, must declare ``manage_positions`` (v3+); and
     the loaded object must actually have that member. No ``getattr`` fallback:
     a v2 artifact is never probed for a member it cannot have.

Nothing here resolves versions remotely or picks "latest": the artifact is a
file the caller pins by path, and its identity is the digest the StrategyRun
recorded. A StrategyRun with no recorded digest / contract version cannot be
verified and is therefore not loadable.

Backtest never imports ``nooshare_core.strategy`` in its own code; the artifact's
code is imported dynamically, only through this gate, only for a run that
asked for it.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import inspect
import sys
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from nooshare_core.backtest.historical_runtime.models import StrategyRunRef
from nooshare_core.backtest.historical_runtime.plugin import (
    ContractVersionError,
    PortfolioAwarePlugin,
    StrategyPlugin,
    check_contract_version,
)
from nooshare_core.backtest.historical_runtime.runner import PreflightError

_CHUNK = 1024 * 1024


class ArtifactPreflightError(PreflightError):
    """The pinned plugin artifact failed verification; the run must not start."""


@dataclass(frozen=True)
class LoadedPlugin:
    """A plugin loaded from a verified, pinned artifact."""

    plugin: StrategyPlugin
    plugin_id: str
    plugin_version: str
    contract_version: str
    artifact_sha256: str
    artifact_path: Path
    artifact_size: int
    wheel_name: str
    wheel_version: str
    entry_point: str

    @property
    def portfolio_aware(self) -> bool:
        return isinstance(self.plugin, PortfolioAwarePlugin)

    @property
    def portfolio_plugin(self) -> PortfolioAwarePlugin:
        """The plugin typed for a portfolio-aware run (checked at load time)."""
        if not isinstance(self.plugin, PortfolioAwarePlugin):
            raise ArtifactPreflightError(
                f"plugin {self.plugin_id!r} was not loaded for a portfolio-aware run"
            )
        return self.plugin

    def identity(self) -> dict[str, object]:
        """Identity fields for the manifest / Evidence Bundle."""
        return {
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "contract_version": self.contract_version,
            "artifact_sha256": self.artifact_sha256,
            "artifact_size": self.artifact_size,
            "artifact_filename": self.artifact_path.name,
            "wheel_name": self.wheel_name,
            "wheel_version": self.wheel_version,
            "entry_point": self.entry_point,
            "portfolio_aware": self.portfolio_aware,
            "verification": "VERIFIED",
        }


def sha256_file(path: Path | str) -> str:
    """SHA-256 of a file's bytes, streamed."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_wheel_identity(path: Path) -> tuple[str, str, list[str]]:
    """``(name, version, namelist)`` from a wheel's ``.dist-info/METADATA``."""
    if not zipfile.is_zipfile(path):
        raise ArtifactPreflightError(
            f"plugin artifact {path.name} is not a wheel (not a zip archive)"
        )
    with zipfile.ZipFile(path) as wheel:
        names = wheel.namelist()
        metadata_files = [n for n in names if n.endswith(".dist-info/METADATA")]
        if len(metadata_files) != 1:
            raise ArtifactPreflightError(
                f"plugin artifact {path.name} has {len(metadata_files)} .dist-info/METADATA "
                "entries; a wheel has exactly one"
            )
        metadata = wheel.read(metadata_files[0]).decode("utf-8", errors="replace")
    name = version = ""
    for line in metadata.splitlines():
        if not line.strip():
            break  # end of the header
        key, _, value = line.partition(":")
        if key == "Name":
            name = value.strip()
        elif key == "Version":
            version = value.strip()
    if not name or not version:
        raise ArtifactPreflightError(
            f"plugin artifact {path.name} METADATA lacks Name / Version"
        )
    return name, version, names


def _parse_entry_point(entry_point: str) -> tuple[str, str]:
    module, sep, attribute = entry_point.partition(":")
    if not sep or not module or not attribute or "." in attribute:
        raise ArtifactPreflightError(
            f"plugin entry point {entry_point!r} must be 'package.module:Attribute'"
        )
    return module, attribute


def _instantiate(
    resolved: object, entry_point: str, run: StrategyRunRef, params: Mapping[str, object]
) -> object:
    """Turn the resolved attribute into a Plugin instance — explicitly.

    An object that already is a StrategyPlugin is used as is. A callable is a
    factory and MUST declare the ``(strategy_run_id, params)`` shape; the
    signature is inspected before the call so a mismatch is a clear rejection
    rather than a TypeError caught and re-guessed.
    """
    # A class is callable and also satisfies the runtime_checkable Protocol's
    # attribute check, so classes / callables are always the factory path.
    if not (inspect.isclass(resolved) or callable(resolved)):
        if isinstance(resolved, StrategyPlugin):
            return resolved
        raise ArtifactPreflightError(
            f"plugin entry point {entry_point!r} resolved to {type(resolved).__name__}, "
            "which is neither a StrategyPlugin instance nor a factory"
        )
    try:
        signature = inspect.signature(resolved)
    except (TypeError, ValueError) as exc:
        raise ArtifactPreflightError(
            f"plugin factory {entry_point!r} has no inspectable signature: {exc}"
        ) from exc
    try:
        signature.bind("strategy-run", {})
    except TypeError as exc:
        raise ArtifactPreflightError(
            f"plugin factory {entry_point!r} must accept (strategy_run_id, params); "
            f"its signature is {signature}"
        ) from exc
    return resolved(run.strategy_run_id, dict(params))


def load_pinned_plugin(
    path: Path | str,
    run: StrategyRunRef,
    *,
    entry_point: str,
    params: Mapping[str, object] | None = None,
    require_portfolio_aware: bool = True,
) -> LoadedPlugin:
    """Verify the pinned artifact against the StrategyRun and load its plugin.

    Raises ``ArtifactPreflightError`` (a ``PreflightError``) for every
    unverifiable or incompatible condition listed in the module docstring.
    """
    artifact = Path(path)
    if not artifact.is_file():
        raise ArtifactPreflightError(f"plugin artifact not found: {artifact}")
    if not run.plugin_artifact_hash:
        raise ArtifactPreflightError(
            f"strategy_run {run.strategy_run_id!r} records no plugin_artifact_sha256; "
            "an artifact without a pinned digest cannot be verified"
        )
    actual = sha256_file(artifact)
    if actual != run.plugin_artifact_hash:
        raise ArtifactPreflightError(
            f"plugin artifact digest mismatch for {artifact.name}: "
            f"strategy_run={run.plugin_artifact_hash[:12]} actual={actual[:12]}"
        )
    try:
        check_contract_version(
            run.contract_version, require_portfolio_aware=require_portfolio_aware
        )
    except ContractVersionError as exc:
        raise ArtifactPreflightError(
            f"strategy_run {run.strategy_run_id!r}: {exc}"
        ) from exc

    wheel_name, wheel_version, names = read_wheel_identity(artifact)
    module_name, attribute = _parse_entry_point(entry_point)
    module_file = module_name.replace(".", "/") + ".py"
    if module_file not in names and module_name.replace(".", "/") + "/__init__.py" not in names:
        raise ArtifactPreflightError(
            f"plugin artifact {artifact.name} ({wheel_name} {wheel_version}) does not "
            f"contain module {module_name!r}"
        )

    wheel_path = str(artifact)
    already_on_path = wheel_path in sys.path
    if not already_on_path:
        sys.path.insert(0, wheel_path)
    try:
        module = importlib.import_module(module_name)
        module_file_resolved = getattr(module, "__file__", None) or ""
        if not module_file_resolved.startswith(wheel_path):
            raise ArtifactPreflightError(
                f"module {module_name!r} was already imported from "
                f"{module_file_resolved!r}, not from the pinned artifact; "
                "refusing to run code other than the pinned build"
            )
        try:
            resolved = getattr(module, attribute)
        except AttributeError as exc:
            raise ArtifactPreflightError(
                f"module {module_name!r} in {artifact.name} has no attribute {attribute!r}"
            ) from exc
        plugin = _instantiate(resolved, entry_point, run, params or {})
    finally:
        if not already_on_path:
            sys.path.remove(wheel_path)

    if not isinstance(plugin, StrategyPlugin):
        raise ArtifactPreflightError(
            f"plugin entry point {entry_point!r} produced a {type(plugin).__name__} "
            "that does not satisfy the StrategyPlugin Protocol"
        )
    if require_portfolio_aware and not isinstance(plugin, PortfolioAwarePlugin):
        raise ArtifactPreflightError(
            f"plugin {run.plugin_id!r} (contract {run.contract_version}) does not "
            "implement manage_positions; a signal-only plugin cannot drive a "
            "portfolio-aware run"
        )
    actual_id = plugin.plugin_id()
    actual_version = plugin.plugin_version()
    if run.plugin_id is not None and actual_id != run.plugin_id:
        raise ArtifactPreflightError(
            f"plugin_id mismatch: strategy_run={run.plugin_id!r} artifact={actual_id!r}"
        )
    if run.plugin_version is not None and actual_version != run.plugin_version:
        raise ArtifactPreflightError(
            f"plugin_version mismatch: strategy_run={run.plugin_version!r} "
            f"artifact={actual_version!r}"
        )
    contract_version = run.contract_version
    assert contract_version is not None  # check_contract_version rejected None
    return LoadedPlugin(
        plugin=plugin,
        plugin_id=actual_id,
        plugin_version=actual_version,
        contract_version=contract_version,
        artifact_sha256=actual,
        artifact_path=artifact,
        artifact_size=artifact.stat().st_size,
        wheel_name=wheel_name,
        wheel_version=wheel_version,
        entry_point=entry_point,
    )


def recover_plugin_artifact(
    bundle: object,
    strategy_run_ref: StrategyRunRef | None = None,
) -> tuple[bytes, dict[str, object]]:
    """Rebuild the pinned artifact's bytes from a frozen Evidence Bundle.

    Three digests must agree before the bytes are returned, and any
    disagreement raises ``ArtifactPreflightError``:

    1. the ``plugin_artifact`` item's own content digest (the item is
       verified through ``InputEvidenceBundle.recover``);
    2. the ``wheel_sha256`` recorded inside the item, compared with a fresh
       SHA-256 of the decoded bytes — a self-consistent item proves only that
       its bytes are what its author recorded, not that they are the artifact
       the StrategyRun pinned;
    3. ``plugin_artifact_hash`` pinned on the StrategyRun — read from the
       bundle's ``strategy_run_ref`` item (which must itself verify), and,
       when the caller holds the live ``strategy_run_ref``, compared with
       that too. An item that is internally consistent but names a different
       wheel than the StrategyRun pinned is refused.
    """
    from nooshare_core.backtest.historical_runtime.evidence_bundle import (
        EvidenceItemName,
        InputEvidenceBundle,
    )

    if isinstance(bundle, dict):
        bundle = InputEvidenceBundle.from_dict(bundle)
    if not isinstance(bundle, InputEvidenceBundle):
        raise ArtifactPreflightError("no input evidence bundle to recover the artifact from")
    try:
        ref_rows = bundle.recover(EvidenceItemName.STRATEGY_RUN_REF)
        rows = bundle.recover(EvidenceItemName.PLUGIN_ARTIFACT)
    except ValueError as exc:
        raise ArtifactPreflightError(
            f"plugin artifact evidence is not recoverable: {exc}"
        ) from exc
    if len(rows) != 1:
        raise ArtifactPreflightError(
            f"plugin_artifact evidence must hold exactly one row, found {len(rows)}"
        )
    if len(ref_rows) != 1:
        raise ArtifactPreflightError(
            "strategy_run_ref evidence must hold exactly one row, found "
            f"{len(ref_rows)}; the pinned artifact hash cannot be read"
        )
    pinned = ref_rows[0].get("plugin_artifact_hash")
    if not pinned:
        raise ArtifactPreflightError(
            "strategy_run_ref evidence records no plugin_artifact_hash; "
            "the recovered bytes cannot be tied to the StrategyRun"
        )
    if strategy_run_ref is not None and strategy_run_ref.plugin_artifact_hash != pinned:
        raise ArtifactPreflightError(
            "plugin artifact pinned digest disagreement: "
            f"strategy_run_ref={strategy_run_ref.plugin_artifact_hash[:12] or 'none'} "
            f"bundle={str(pinned)[:12]}"
        )
    row = rows[0]
    try:
        raw = base64.b64decode(str(row["wheel_bytes_b64"]))
    except (KeyError, ValueError) as exc:
        raise ArtifactPreflightError(f"plugin_artifact evidence is malformed: {exc}") from exc
    actual = hashlib.sha256(raw).hexdigest()
    recorded = str(row.get("wheel_sha256"))
    if actual != recorded:
        raise ArtifactPreflightError(
            f"recovered artifact digest mismatch: recorded={recorded[:12]} "
            f"actual={actual[:12]}"
        )
    if actual != pinned:
        raise ArtifactPreflightError(
            "recovered artifact is not the one the StrategyRun pinned: "
            f"strategy_run={str(pinned)[:12]} artifact={actual[:12]}"
        )
    identity_sha = row.get("artifact_sha256")
    if identity_sha is not None and identity_sha != actual:
        raise ArtifactPreflightError(
            "plugin_artifact evidence identity disagrees with its bytes: "
            f"identity={str(identity_sha)[:12]} actual={actual[:12]}"
        )
    return raw, row


def recover_plugin_factory_args(bundle: object) -> tuple[str, dict[str, object]]:
    """The exact ``(strategy_run_id, params)`` a plugin factory was called with.

    Both come from verified Evidence Bundle items: the StrategyRun id from
    ``strategy_run_ref`` and the parameters from ``strategy_run_params`` (which
    also checks its own ``params_sha256``). Rebuilding the factory from the
    recovered wheel with these arguments reproduces the plugin that ran.
    """
    from nooshare_core.backtest.historical_runtime.evidence_bundle import (
        EvidenceItemName,
        InputEvidenceBundle,
    )

    if isinstance(bundle, dict):
        bundle = InputEvidenceBundle.from_dict(bundle)
    if not isinstance(bundle, InputEvidenceBundle):
        raise ArtifactPreflightError("no input evidence bundle to recover the factory arguments")
    try:
        ref_rows = bundle.recover(EvidenceItemName.STRATEGY_RUN_REF)
        params = bundle.recover_strategy_run_params()
    except ValueError as exc:
        raise ArtifactPreflightError(
            f"plugin factory arguments are not recoverable: {exc}"
        ) from exc
    if len(ref_rows) != 1 or not ref_rows[0].get("strategy_run_id"):
        raise ArtifactPreflightError(
            "strategy_run_ref evidence must hold exactly one row with a strategy_run_id"
        )
    return str(ref_rows[0]["strategy_run_id"]), params


__all__ = [
    "ArtifactPreflightError",
    "LoadedPlugin",
    "load_pinned_plugin",
    "read_wheel_identity",
    "recover_plugin_artifact",
    "recover_plugin_factory_args",
    "sha256_file",
]
