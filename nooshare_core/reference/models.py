"""Pydantic models for reference data manifests."""

from __future__ import annotations

import re
from datetime import date, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_URL_RE = re.compile(r"^https?://\S+$")


class DatasetKind(StrEnum):
    RAW = "raw"
    NORMALIZED = "normalized"
    GENERATED = "generated"


class SourceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    publisher: str | None = None
    notes: str | None = None

    @field_validator("url")
    @classmethod
    def _url_valid(cls, value: str) -> str:
        if not _URL_RE.match(value):
            raise ValueError("source.url must be an http(s) URL")
        return value


class LicenseInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    url: str | None = None

    @field_validator("url")
    @classmethod
    def _url_valid(cls, value: str | None) -> str | None:
        if value is not None and not _URL_RE.match(value):
            raise ValueError("license.url must be an http(s) URL")
        return value


class DatasetEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    kind: DatasetKind
    path: str = Field(min_length=1)
    format: str = Field(min_length=1)
    version: str = Field(min_length=1)
    published_at: date
    retrieved_at: datetime | None = None
    source: SourceInfo
    license: LicenseInfo
    sha256: str
    bytes: int = Field(ge=0)
    rows: int | None = Field(default=None, ge=0)
    generated_from: list[str] = Field(default_factory=list)
    notes: str | None = None

    @field_validator("sha256")
    @classmethod
    def _sha256_valid(cls, value: str) -> str:
        if not _SHA256_RE.match(value):
            raise ValueError("sha256 must be a lowercase 64-character hex digest")
        return value

    @field_validator("path")
    @classmethod
    def _path_valid(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("path must be a safe relative POSIX path")
        if not path.parts or path.parts[0] != "datasets":
            raise ValueError("path must be under datasets/")
        return value

    @model_validator(mode="after")
    def _kind_consistency(self) -> "DatasetEntry":
        if self.kind in (DatasetKind.NORMALIZED, DatasetKind.GENERATED) and not self.generated_from:
            raise ValueError("normalized/generated datasets must reference generated_from ids")
        if self.kind == DatasetKind.RAW and self.generated_from:
            raise ValueError("raw datasets must not declare generated_from")
        if self.id in self.generated_from:
            raise ValueError("dataset cannot be generated from itself")
        return self


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(min_length=1)
    datasets: list[DatasetEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> "Manifest":
        seen: set[str] = set()
        for entry in self.datasets:
            if entry.id in seen:
                raise ValueError(f"duplicate dataset id: {entry.id}")
            seen.add(entry.id)
        return self

    def to_json_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)
