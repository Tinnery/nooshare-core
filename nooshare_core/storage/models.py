"""Data models returned by the RustFS storage client."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True, slots=True)
class BucketInfo:
    name: str
    creation_date: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "creation_date": _iso(self.creation_date)}


@dataclass(frozen=True, slots=True)
class ObjectMetadata:
    bucket: str
    key: str
    size: int
    etag: str | None = None
    content_type: str | None = None
    last_modified: datetime | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "key": self.key,
            "size": self.size,
            "etag": self.etag,
            "content_type": self.content_type,
            "last_modified": _iso(self.last_modified),
            "metadata": dict(self.metadata),
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class UploadResult:
    bucket: str
    key: str
    size: int
    sha256: str
    etag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "key": self.key,
            "size": self.size,
            "sha256": self.sha256,
            "etag": self.etag,
        }


@dataclass(frozen=True, slots=True)
class DownloadResult:
    bucket: str
    key: str
    size: int
    sha256: str
    data: bytes | None = None
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "key": self.key,
            "size": self.size,
            "sha256": self.sha256,
            "path": str(self.path) if self.path is not None else None,
        }


@dataclass(frozen=True, slots=True)
class BucketHealth:
    bucket: str
    ok: bool
    endpoint: str

    def to_dict(self) -> dict[str, Any]:
        return {"bucket": self.bucket, "ok": self.ok, "endpoint": self.endpoint}
