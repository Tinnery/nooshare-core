"""Reference data manifest registry, verification and loading API."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .exceptions import (
    DatasetNotFoundError,
    ManifestError,
    ReferenceDataError,
    ReferenceIntegrityError,
    ReferenceRegistrationError,
)
from .models import DatasetEntry, DatasetKind, Manifest

DEFAULT_REFERENCE_ROOT = Path(__file__).resolve().parent
_CHUNK_SIZE = 1024 * 1024


def sha256_file(path: str | os.PathLike[str]) -> str:
    """Compute a streaming SHA-256 digest for a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


class VerificationResult:
    """Result of verifying one manifest dataset entry."""

    def __init__(
        self,
        *,
        dataset_id: str,
        ok: bool,
        path: str,
        expected_sha256: str,
        actual_sha256: str | None,
        expected_bytes: int,
        actual_bytes: int | None,
        errors: list[str] | None = None,
    ) -> None:
        self.dataset_id = dataset_id
        self.ok = ok
        self.path = path
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        self.expected_bytes = expected_bytes
        self.actual_bytes = actual_bytes
        self.errors = list(errors or [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "ok": self.ok,
            "path": self.path,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "expected_bytes": self.expected_bytes,
            "actual_bytes": self.actual_bytes,
            "errors": list(self.errors),
        }


class ReferenceRegistry:
    """Manage reference datasets rooted at ``nooshare_data/reference``."""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self.root = Path(root) if root is not None else DEFAULT_REFERENCE_ROOT

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.json"

    def load_manifest(self) -> Manifest:
        try:
            raw = self.manifest_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ManifestError(f"Unable to read manifest: {self.manifest_path}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ManifestError("Reference manifest is not valid JSON") from exc
        try:
            return Manifest.model_validate(data)
        except ValidationError as exc:
            raise ManifestError(
                f"Reference manifest failed validation: {exc.error_count()} error(s)"
            ) from exc

    def write_manifest(self, manifest: Manifest) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(manifest.to_json_dict(), ensure_ascii=False, indent=2, sort_keys=False)
            + "\n"
        )
        fd, temp_name = tempfile.mkstemp(prefix=".manifest.", suffix=".json", dir=self.root)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(temp_path, self.manifest_path)
        except Exception:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise

    def list_datasets(self, kind: DatasetKind | str | None = None) -> list[DatasetEntry]:
        manifest = self.load_manifest()
        if kind is None:
            return list(manifest.datasets)
        try:
            kind_value = DatasetKind(kind)
        except ValueError as exc:
            raise ReferenceDataError(f"Unknown dataset kind: {kind}") from exc
        return [entry for entry in manifest.datasets if entry.kind == kind_value]

    def get_dataset(self, dataset_id: str) -> DatasetEntry:
        for entry in self.load_manifest().datasets:
            if entry.id == dataset_id:
                return entry
        raise DatasetNotFoundError(f"Reference dataset not found: {dataset_id}")

    def resolve_path(self, entry: DatasetEntry) -> Path:
        root = self.root.resolve()
        path = (root / entry.path).resolve()
        if not path.is_relative_to(root):
            raise ReferenceDataError(f"Dataset path escapes reference root: {entry.id}")
        return path

    def verify_dataset(self, dataset_id: str) -> VerificationResult:
        entry = self.get_dataset(dataset_id)
        return self._verify_entry(entry)

    def _verify_entry(self, entry: DatasetEntry) -> VerificationResult:
        errors: list[str] = []
        path = self.resolve_path(entry)
        actual_bytes: int | None = None
        actual_sha256: str | None = None
        if not path.is_file():
            errors.append("file_missing")
        else:
            try:
                actual_bytes = path.stat().st_size
                actual_sha256 = sha256_file(path)
            except OSError:
                errors.append("file_unreadable")
            else:
                if actual_bytes != entry.bytes:
                    errors.append("size_mismatch")
                if actual_sha256 != entry.sha256:
                    errors.append("sha256_mismatch")
        return VerificationResult(
            dataset_id=entry.id,
            ok=not errors,
            path=entry.path,
            expected_sha256=entry.sha256,
            actual_sha256=actual_sha256,
            expected_bytes=entry.bytes,
            actual_bytes=actual_bytes,
            errors=errors,
        )

    def verify_all(self) -> list[VerificationResult]:
        return [self._verify_entry(entry) for entry in self.load_manifest().datasets]

    def verify(self, dataset_id: str | None = None) -> list[VerificationResult]:
        if dataset_id:
            return [self.verify_dataset(dataset_id)]
        return self.verify_all()

    def read_dataset_bytes(self, dataset_id: str) -> bytes:
        entry = self.get_dataset(dataset_id)
        result = self._verify_entry(entry)
        if not result.ok:
            raise ReferenceIntegrityError(
                f"Reference dataset failed verification: {dataset_id} ({', '.join(result.errors)})"
            )
        return self.resolve_path(entry).read_bytes()

    def load_dataset(self, dataset_id: str) -> Any:
        entry = self.get_dataset(dataset_id)
        raw = self.read_dataset_bytes(dataset_id)
        if entry.format == "json":
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ReferenceDataError(
                    f"Reference dataset is not valid JSON: {dataset_id}"
                ) from exc
        if entry.format == "csv":
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ReferenceDataError(
                    f"Reference dataset is not UTF-8 CSV: {dataset_id}"
                ) from exc
            return list(csv.DictReader(text.splitlines()))
        return raw

    def register_dataset(
        self,
        entry: DatasetEntry | Mapping[str, Any],
        *,
        replace: bool = False,
        write: bool = True,
    ) -> DatasetEntry:
        if isinstance(entry, DatasetEntry):
            validated = entry
        else:
            try:
                validated = DatasetEntry.model_validate(entry)
            except ValidationError as exc:
                raise ReferenceRegistrationError(
                    f"Dataset entry failed validation: {exc.error_count()} error(s)"
                ) from exc
        manifest = self.load_manifest()
        result = self._verify_entry(validated)
        if not result.ok:
            raise ReferenceRegistrationError(
                f"Dataset file failed verification: {validated.id} ({', '.join(result.errors)})"
            )
        ids = {item.id for item in manifest.datasets}
        if validated.id in ids and not replace:
            raise ReferenceRegistrationError(f"Dataset id already registered: {validated.id}")
        datasets = [item for item in manifest.datasets if not (replace and item.id == validated.id)]
        datasets.append(validated)
        updated = Manifest(schema_version=manifest.schema_version, datasets=datasets)
        if write:
            self.write_manifest(updated)
        return validated
