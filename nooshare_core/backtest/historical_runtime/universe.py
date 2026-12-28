"""P1 Universe — an ordered, fingerprinted set of listing identities.

A Universe is the multi-security generalization of P0's single listing. Identity
is always the Marketdata Listing UUID (text form), never a bare stock code
(matrix.md §4). The order is canonicalized (sorted) so the same membership always
yields the same content hash — this is what the Universe input fingerprint and
the "same input -> same result" P1 acceptance hinge on.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class Universe:
    """Immutable, deterministically ordered set of listing identities."""

    listing_ids: tuple[str, ...]

    @classmethod
    def of(cls, listing_ids: Iterable[str]) -> Universe:
        """Build a Universe, de-duplicating and sorting for deterministic order."""
        ids = tuple(sorted({str(x) for x in listing_ids}))
        if not ids:
            raise ValueError("Universe must contain at least one listing_id")
        return cls(listing_ids=ids)

    def __len__(self) -> int:
        return len(self.listing_ids)

    def __iter__(self) -> Iterator[str]:
        return iter(self.listing_ids)

    def __contains__(self, listing_id: object) -> bool:
        return listing_id in self.listing_ids

    def content_hash(self) -> str:
        """SHA-256 over the canonical (sorted, de-duplicated) membership."""
        canonical = json.dumps(list(self.listing_ids), separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def tag(self) -> str:
        """Short stable identifier for use in fingerprints/manifests."""
        return f"universe[{len(self.listing_ids)}]:{self.content_hash()[:16]}"
