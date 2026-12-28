"""Compatibility re-export for the Plugin Artifact builder."""

from nooshare_core.strategy.artifacts.build import (  # noqa: F401
    REPO_ROOT,
    ArtifactError,
    PluginArtifact,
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
