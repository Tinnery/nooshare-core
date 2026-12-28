"""Reference data exceptions."""

from __future__ import annotations


class ReferenceDataError(Exception):
    """Base class for reference data failures."""


class ManifestError(ReferenceDataError):
    """The reference manifest is missing or invalid."""


class DatasetNotFoundError(ReferenceDataError):
    """A dataset id is not present in the manifest."""


class ReferenceIntegrityError(ReferenceDataError):
    """A reference dataset failed existence/size/SHA-256 verification."""


class ReferenceRegistrationError(ReferenceDataError):
    """A dataset could not be registered in the manifest."""
