"""Reference data registry, integrity verification and loading."""

from .exceptions import (
    DatasetNotFoundError,
    ManifestError,
    ReferenceDataError,
    ReferenceIntegrityError,
    ReferenceRegistrationError,
)
from .models import (
    DatasetEntry,
    DatasetKind,
    LicenseInfo,
    Manifest,
    SourceInfo,
)
from .registry import (
    DEFAULT_REFERENCE_ROOT,
    ReferenceRegistry,
    VerificationResult,
    sha256_file,
)

__all__ = [
    "DEFAULT_REFERENCE_ROOT",
    "DatasetEntry",
    "DatasetKind",
    "DatasetNotFoundError",
    "LicenseInfo",
    "Manifest",
    "ManifestError",
    "ReferenceDataError",
    "ReferenceIntegrityError",
    "ReferenceRegistry",
    "ReferenceRegistrationError",
    "SourceInfo",
    "VerificationResult",
    "sha256_file",
]
