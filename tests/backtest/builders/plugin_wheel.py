"""Build a real wheel (zipfile) in a temp dir for plugin-artifact Preflight tests.

No ``uv build``, no network: a minimal PEP 427-style archive that ``zipimport``
can import and that carries ``*.dist-info/METADATA`` with Name / Version.
"""

from __future__ import annotations

import zipfile
from pathlib import Path


def build_wheel(
    directory: Path,
    source: str,
    *,
    name: str = "plugin_fixture",
    version: str = "0.1.0",
    include_module: bool = True,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    dist = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}/__init__.py", "")
        if include_module:
            archive.writestr(f"{name}/thesis.py", source)
        archive.writestr(
            f"{dist}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n",
        )
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\n")
        archive.writestr(f"{dist}/RECORD", "")
    return wheel


