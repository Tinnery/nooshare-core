"""Compatibility re-export for the Plugin Artifact builder.

The canonical implementation lives in ``nooshare_core.strategy.contract.artifact``
(the module existing callers and tests patch), which remains the single
authority for building independent plugin wheels.
"""

from nooshare_core.strategy.contract.artifact import (  # noqa: F401
    REPO_ROOT,
    ArtifactError,
    PluginArtifact,
    _plugin_mapping,
    _rewrite_plugin_source,
    build_plugin_artifact,
    repo_commit,
    resolve_run_identity,
    sha256_file,
    verify_plugin_artifact,
)

__all__ = [
    "REPO_ROOT",
    "ArtifactError",
    "PluginArtifact",
    "build_plugin_artifact",
    "repo_commit",
    "resolve_run_identity",
    "sha256_file",
    "verify_plugin_artifact",
]
