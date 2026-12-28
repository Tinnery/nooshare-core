"""Reference data registry and integrity tests (unit)."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from nooshare_data.reference import (
    DEFAULT_REFERENCE_ROOT,
    DatasetEntry,
    DatasetKind,
    DatasetNotFoundError,
    Manifest,
    ReferenceDataError,
    ReferenceIntegrityError,
    ReferenceRegistry,
    ReferenceRegistrationError,
    sha256_file,
)

pytestmark = pytest.mark.unit


def test_manifest_and_actual_assets():
    registry = ReferenceRegistry()
    manifest = registry.load_manifest()
    assert manifest.schema_version == "1.0"
    entries = registry.list_datasets()
    assert [entry.id for entry in entries] == [
        "worldbank_countries_raw",
        "worldbank_countries_normalized",
    ]
    raw = registry.get_dataset("worldbank_countries_raw")
    normalized = registry.get_dataset("worldbank_countries_normalized")
    assert raw.kind == DatasetKind.RAW
    assert normalized.kind == DatasetKind.NORMALIZED
    assert normalized.generated_from == ["worldbank_countries_raw"]
    for entry in entries:
        assert entry.source.name == "World Bank Country API"
        assert entry.source.url.startswith("https://api.worldbank.org/")
        assert entry.version == "2026-12-28"
        assert entry.published_at == date(2026, 12, 27)
        assert entry.license.name == "CC BY 4.0"
        assert registry.resolve_path(entry).is_file()
    assert len(registry.list_datasets("raw")) == 1
    assert len(registry.list_datasets("normalized")) == 1
    assert registry.list_datasets("generated") == []
    with pytest.raises(ReferenceDataError):
        registry.list_datasets("unknown-kind")


def test_verify_all_and_load_datasets():
    registry = ReferenceRegistry()
    results = registry.verify_all()
    assert len(results) == 2
    assert all(result.ok for result in results)
    for result in results:
        assert result.actual_sha256 == result.expected_sha256
        assert result.actual_bytes == result.expected_bytes
    raw = registry.load_dataset("worldbank_countries_raw")
    assert raw[0]["total"] == 296
    assert len(raw[1]) == 296
    normalized = registry.load_dataset("worldbank_countries_normalized")
    assert len(normalized) == 296
    assert normalized[0]["id"] == "ABW"
    assert "name" in normalized[0]
    sha = hashlib.sha256(
        (DEFAULT_REFERENCE_ROOT / "datasets/raw/worldbank_countries_2026-12-28.json").read_bytes()
    ).hexdigest()
    assert sha == registry.get_dataset("worldbank_countries_raw").sha256


def test_integrity_failure_is_reported_and_blocks_loading(tmp_path):
    root = tmp_path / "reference"
    shutil.copytree(DEFAULT_REFERENCE_ROOT, root)
    target = root / "datasets/raw/worldbank_countries_2026-12-28.json"
    target.write_bytes(target.read_bytes() + b"\n")
    registry = ReferenceRegistry(root)
    result = registry.verify_dataset("worldbank_countries_raw")
    assert result.ok is False
    assert "size_mismatch" in result.errors
    assert "sha256_mismatch" in result.errors
    with pytest.raises(ReferenceIntegrityError):
        registry.read_dataset_bytes("worldbank_countries_raw")
    with pytest.raises(ReferenceIntegrityError):
        registry.load_dataset("worldbank_countries_raw")
    all_results = {item.dataset_id: item for item in registry.verify_all()}
    assert all_results["worldbank_countries_raw"].ok is False
    assert all_results["worldbank_countries_normalized"].ok is True


def test_missing_dataset_raises():
    registry = ReferenceRegistry()
    with pytest.raises(DatasetNotFoundError):
        registry.get_dataset("does_not_exist")
    with pytest.raises(DatasetNotFoundError):
        registry.verify_dataset("does_not_exist")


def test_manifest_schema_file_is_present_and_valid_json():
    schema_path = DEFAULT_REFERENCE_ROOT / "schemas/manifest.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["type"] == "object"
    assert "datasets" in schema["properties"]


def test_registration_validation_and_persistence(tmp_path):
    root = tmp_path / "reference"
    (root / "datasets/raw").mkdir(parents=True)
    Registry = ReferenceRegistry(root)
    Registry.write_manifest(Manifest(schema_version="1.0", datasets=[]))

    data = b'{"hello": "world"}\n'
    data_path = root / "datasets/raw/example.json"
    data_path.write_bytes(data)
    digest = sha256_file(data_path)
    entry_data = {
        "id": "example_raw",
        "title": "Example raw dataset",
        "description": "Temporary test dataset",
        "kind": "raw",
        "path": "datasets/raw/example.json",
        "format": "json",
        "version": "1",
        "published_at": "2026-01-01",
        "source": {"name": "Test source", "url": "https://example.org/source"},
        "license": {"name": "CC0-1.0", "url": "https://creativecommons.org/publicdomain/zero/1.0/"},
        "sha256": digest,
        "bytes": len(data),
        "rows": 1,
    }
    entry = Registry.register_dataset(entry_data)
    assert isinstance(entry, DatasetEntry)
    assert [item.id for item in Registry.list_datasets()] == ["example_raw"]
    assert Registry.verify_dataset("example_raw").ok is True
    assert Registry.load_dataset("example_raw") == {"hello": "world"}

    with pytest.raises(ReferenceRegistrationError):
        Registry.register_dataset(entry_data)

    # Normalized/generated entries require provenance.
    bad_entry = {
        **entry_data,
        "id": "normalized_bad",
        "kind": "normalized",
        "path": "datasets/raw/example.json",
    }
    with pytest.raises(ValidationError):
        DatasetEntry.model_validate(bad_entry)

    # Path traversal and absolute paths are rejected by the manifest model.
    with pytest.raises(ValidationError):
        DatasetEntry.model_validate({**entry_data, "path": "../escape.json"})
    with pytest.raises(ValidationError):
        DatasetEntry.model_validate({**entry_data, "path": "/tmp/escape.json"})

    # A mismatched checksum cannot be registered.
    with pytest.raises(ReferenceRegistrationError):
        Registry.register_dataset({**entry_data, "id": "bad_hash", "sha256": "0" * 64})

    # Replacement is explicit.
    updated = Registry.register_dataset({**entry_data, "title": "Updated title"}, replace=True)
    assert updated.title == "Updated title"
    assert len(Registry.list_datasets()) == 1


def test_generated_entry_model_accepts_generated_from():
    entry = DatasetEntry(
        id="generated_report",
        title="Generated report",
        description="Derived report",
        kind="generated",
        path="datasets/generated/report.json",
        format="json",
        version="1",
        published_at=date(2026, 1, 1),
        retrieved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        source={"name": "Local", "url": "https://example.org"},
        license={"name": "CC0-1.0"},
        sha256="a" * 64,
        bytes=0,
        generated_from=["example_raw"],
    )
    assert entry.kind == DatasetKind.GENERATED
    assert entry.generated_from == ["example_raw"]
