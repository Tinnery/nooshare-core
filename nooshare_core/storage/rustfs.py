"""RustFS object storage client using the S3 compatible API."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nooshare_core.config import RustFSConfig, load_settings

from .exceptions import (
    StorageBucketNotFoundError,
    StorageConfigurationError,
    StorageConnectionError,
    StorageError,
    StorageIntegrityError,
    StorageObjectNotFoundError,
    StorageOperationError,
)
from .models import (
    BucketHealth,
    BucketInfo,
    DownloadResult,
    ObjectMetadata,
    UploadResult,
)

logger = logging.getLogger(__name__)

_NOT_FOUND_CODES = {"404", "NoSuchKey", "NoSuchBucket", "NotFound", "Not Found"}
_CHUNK_SIZE = 1024 * 1024


def _strip_etag(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).strip('"')


class RustFSClient:
    """Thin, exception-translating S3 client for RustFS.

    The underlying boto3 client can be injected for tests/mocks.  Context manager
    usage guarantees the client is closed even when operations fail.
    """

    def __init__(
        self,
        config: RustFSConfig | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        self.config = config or load_settings().rustfs
        self._owns_client = client is None
        self._client = client if client is not None else self._build_client(self.config)
        self._closed = False

    @staticmethod
    def _build_client(config: RustFSConfig) -> Any:
        if not config.endpoint or not config.endpoint.strip():
            raise StorageConfigurationError("RustFS endpoint is required")
        if not config.access_key or not config.secret_key:
            raise StorageConfigurationError("RustFS access_key and secret_key are required")
        import boto3
        from botocore.config import Config as BotocoreConfig

        try:
            return boto3.client(
                "s3",
                endpoint_url=config.endpoint,
                aws_access_key_id=config.access_key,
                aws_secret_access_key=config.secret_key,
                region_name=config.region,
                verify=config.verify_ssl,
                config=BotocoreConfig(
                    signature_version="s3v4",
                    s3={"addressing_style": config.addressing_style},
                    connect_timeout=config.connect_timeout,
                    read_timeout=config.read_timeout,
                    retries={"max_attempts": 3, "mode": "standard"},
                ),
            )
        except Exception as exc:
            raise StorageConfigurationError("Unable to create RustFS client") from exc

    @property
    def client(self) -> Any:
        return self._client

    def _ensure_open(self) -> None:
        if self._closed:
            raise StorageError("RustFS client has been closed")

    def close(self) -> None:
        if self._closed:
            return
        close = getattr(self._client, "close", None)
        if callable(close):
            close()
        self._closed = True

    def __enter__(self) -> "RustFSClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _bucket(self, bucket: str | None) -> str:
        name = bucket or self.config.bucket
        if not name or not name.strip():
            raise StorageConfigurationError("RustFS bucket is required")
        return name

    def _translate(
        self, exc: Exception, operation: str, *, bucket: str | None = None
    ) -> StorageError:
        from botocore.exceptions import (
            ClientError,
            ConnectTimeoutError,
            EndpointConnectionError,
            NoCredentialsError,
            ReadTimeoutError,
        )

        if isinstance(exc, ClientError):
            response = exc.response or {}
            error = response.get("Error") or {}
            code = str(error.get("Code") or "Unknown")
            status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
            if code in _NOT_FOUND_CODES or status == 404:
                if operation == "head_bucket":
                    return StorageBucketNotFoundError(f"RustFS bucket not found: {bucket}")
                return StorageObjectNotFoundError(f"RustFS object not found for {operation}")
            return StorageOperationError(f"RustFS operation {operation} failed (code {code})")
        if isinstance(exc, NoCredentialsError):
            return StorageConfigurationError("RustFS credentials are missing")
        if isinstance(exc, (EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError)):
            return StorageConnectionError(f"RustFS endpoint connection failed during {operation}")
        return StorageOperationError(f"RustFS operation {operation} failed")

    def _call(self, operation: str, func, *args, bucket: str | None = None, **kwargs):
        self._ensure_open()
        try:
            return func(*args, **kwargs)
        except StorageError:
            raise
        except Exception as exc:
            raise self._translate(exc, operation, bucket=bucket) from exc

    @staticmethod
    def _hash_file(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size

    @staticmethod
    def _hash_bytes(data: bytes) -> tuple[str, int]:
        return hashlib.sha256(data).hexdigest(), len(data)

    def check_bucket_health(self, bucket: str | None = None) -> BucketHealth:
        """Verify bucket accessibility with a HEAD request."""
        name = self._bucket(bucket)
        self._call(
            "head_bucket",
            self._client.head_bucket,
            Bucket=name,
            bucket=name,
        )
        return BucketHealth(bucket=name, ok=True, endpoint=self.config.endpoint)

    def list_buckets(self) -> list[BucketInfo]:
        response = self._call("list_buckets", self._client.list_buckets)
        buckets = response.get("Buckets") or []
        return [
            BucketInfo(
                name=str(item.get("Name", "")),
                creation_date=item.get("CreationDate"),
            )
            for item in buckets
            if item.get("Name")
        ]

    def upload_bytes(
        self,
        data: bytes,
        key: str,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> UploadResult:
        if not isinstance(data, (bytes, bytearray)):
            raise StorageOperationError("upload_bytes expects bytes")
        if not key or not key.strip():
            raise StorageOperationError("Object key is required")
        name = self._bucket(bucket)
        digest, size = self._hash_bytes(bytes(data))
        stored_metadata = {str(k).lower(): str(v) for k, v in (metadata or {}).items()}
        stored_metadata["sha256"] = digest
        kwargs: dict[str, Any] = {
            "Bucket": name,
            "Key": key,
            "Body": bytes(data),
            "Metadata": stored_metadata,
        }
        if content_type:
            kwargs["ContentType"] = content_type
        response = self._call("put_object", self._client.put_object, bucket=name, **kwargs)
        return UploadResult(
            bucket=name,
            key=key,
            size=size,
            sha256=digest,
            etag=_strip_etag(response.get("ETag")),
        )

    def upload_file(
        self,
        local_path: str | os.PathLike[str],
        key: str,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> UploadResult:
        path = Path(local_path)
        if not path.is_file():
            raise StorageOperationError(f"Local file not found: {path}")
        if not key or not key.strip():
            raise StorageOperationError("Object key is required")
        name = self._bucket(bucket)
        digest, size = self._hash_file(path)
        stored_metadata = {str(k).lower(): str(v) for k, v in (metadata or {}).items()}
        stored_metadata["sha256"] = digest
        kwargs: dict[str, Any] = {
            "Bucket": name,
            "Key": key,
            "Metadata": stored_metadata,
            "ContentLength": size,
        }
        if content_type:
            kwargs["ContentType"] = content_type
        try:
            with path.open("rb") as handle:
                response = self._call(
                    "put_object", self._client.put_object, Body=handle, bucket=name, **kwargs
                )
        except OSError as exc:
            raise StorageOperationError(f"Unable to read local file: {path}") from exc
        return UploadResult(
            bucket=name,
            key=key,
            size=size,
            sha256=digest,
            etag=_strip_etag(response.get("ETag")),
        )

    def _head_object(self, name: str, key: str) -> ObjectMetadata:
        response = self._call(
            "head_object",
            self._client.head_object,
            Bucket=name,
            Key=key,
            bucket=name,
        )
        metadata = {str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()}
        return ObjectMetadata(
            bucket=name,
            key=key,
            size=int(response.get("ContentLength") or 0),
            etag=_strip_etag(response.get("ETag")),
            content_type=response.get("ContentType"),
            last_modified=response.get("LastModified"),
            metadata=metadata,
            sha256=metadata.get("sha256"),
        )

    def get_object_metadata(self, key: str, *, bucket: str | None = None) -> ObjectMetadata:
        name = self._bucket(bucket)
        if not key:
            raise StorageOperationError("Object key is required")
        return self._head_object(name, key)

    def object_exists(self, key: str, *, bucket: str | None = None) -> bool:
        name = self._bucket(bucket)
        if not key:
            return False
        try:
            self._head_object(name, key)
            return True
        except StorageObjectNotFoundError:
            return False

    def _read_body(
        self, name: str, key: str, expected_sha256: str | None
    ) -> tuple[bytes, str, str | None]:
        response = self._call(
            "get_object",
            self._client.get_object,
            Bucket=name,
            Key=key,
            bucket=name,
        )
        metadata = {str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()}
        expected = expected_sha256 or metadata.get("sha256")
        body = response.get("Body")
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        try:
            if body is not None:
                for chunk in iter(lambda: body.read(_CHUNK_SIZE), b""):
                    digest.update(chunk)
                    chunks.append(chunk)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        actual = digest.hexdigest()
        if expected and actual != expected:
            raise StorageIntegrityError(
                f"Object integrity check failed for {key}: expected {expected}, got {actual}"
            )
        return b"".join(chunks), actual, expected

    def download_bytes(
        self,
        key: str,
        *,
        bucket: str | None = None,
        expected_sha256: str | None = None,
    ) -> DownloadResult:
        name = self._bucket(bucket)
        if not key:
            raise StorageOperationError("Object key is required")
        data, digest, _ = self._read_body(name, key, expected_sha256)
        return DownloadResult(
            bucket=name,
            key=key,
            size=len(data),
            sha256=digest,
            data=data,
        )

    def download_file(
        self,
        key: str,
        destination: str | os.PathLike[str],
        *,
        bucket: str | None = None,
        expected_sha256: str | None = None,
        overwrite: bool = True,
    ) -> DownloadResult:
        name = self._bucket(bucket)
        if not key:
            raise StorageOperationError("Object key is required")
        dest = Path(destination)
        if dest.exists() and not overwrite:
            raise StorageOperationError(f"Destination already exists: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        response = self._call(
            "get_object",
            self._client.get_object,
            Bucket=name,
            Key=key,
            bucket=name,
        )
        metadata = {str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()}
        expected = expected_sha256 or metadata.get("sha256")
        body = response.get("Body")
        digest = hashlib.sha256()
        size = 0
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=dest.parent, prefix=f".{dest.name}.", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                if body is not None:
                    for chunk in iter(lambda: body.read(_CHUNK_SIZE), b""):
                        handle.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            actual = digest.hexdigest()
            if expected and actual != expected:
                raise StorageIntegrityError(
                    f"Object integrity check failed for {key}: expected {expected}, got {actual}"
                )
            os.replace(temp_path, dest)
            temp_path = None
            return DownloadResult(
                bucket=name,
                key=key,
                size=size,
                sha256=actual,
                path=dest,
            )
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def verify_object(
        self,
        key: str,
        *,
        bucket: str | None = None,
        expected_sha256: str | None = None,
    ) -> str:
        """Verify object content against expected or stored SHA-256 and return its digest."""
        result = self.download_bytes(key, bucket=bucket, expected_sha256=expected_sha256)
        return result.sha256

    def list_objects(self, prefix: str = "", *, bucket: str | None = None) -> list[ObjectMetadata]:
        name = self._bucket(bucket)
        paginator = self._call(
            "list_objects",
            self._client.get_paginator,
            "list_objects_v2",
            bucket=name,
        )
        items: list[ObjectMetadata] = []
        try:
            for page in paginator.paginate(Bucket=name, Prefix=prefix):
                for item in page.get("Contents") or []:
                    items.append(
                        ObjectMetadata(
                            bucket=name,
                            key=str(item.get("Key", "")),
                            size=int(item.get("Size") or 0),
                            etag=_strip_etag(item.get("ETag")),
                            last_modified=item.get("LastModified"),
                            metadata={},
                            sha256=None,
                        )
                    )
        except Exception as exc:
            raise self._translate(exc, "list_objects", bucket=name) from exc
        return items
