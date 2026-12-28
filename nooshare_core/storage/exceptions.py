"""RustFS / S3 compatible object storage exceptions."""

from __future__ import annotations


class StorageError(Exception):
    """Base class for object storage failures."""


class StorageConfigurationError(StorageError):
    """Invalid or incomplete RustFS configuration."""


class StorageConnectionError(StorageError):
    """The object storage endpoint could not be reached."""


class StorageObjectNotFoundError(StorageError):
    """A requested object or bucket does not exist."""


class StorageBucketNotFoundError(StorageObjectNotFoundError):
    """A requested bucket does not exist."""


class StorageOperationError(StorageError):
    """An S3 operation failed."""


class StorageIntegrityError(StorageError):
    """Downloaded object content did not match its expected SHA-256 digest."""
