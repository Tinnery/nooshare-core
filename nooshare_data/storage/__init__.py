"""RustFS / S3-compatible object storage client."""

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
from .rustfs import RustFSClient

__all__ = [
    "BucketHealth",
    "BucketInfo",
    "DownloadResult",
    "ObjectMetadata",
    "RustFSClient",
    "StorageBucketNotFoundError",
    "StorageConfigurationError",
    "StorageConnectionError",
    "StorageError",
    "StorageIntegrityError",
    "StorageObjectNotFoundError",
    "StorageOperationError",
    "UploadResult",
]
