"""Listing identity resolution for the canonical execution path.

The limit-rule resolver and the ST stock-pool policy need two Marketdata facts:
which board a listing trades on (exchange + symbol code) and whether it was under
a risk warning on the execution day. Neither may be inferred from a code prefix
or defaulted silently — an unresolved identity makes the kernel conservative
(rejecting trades it cannot price-limit-check), and the run manifest discloses
which source was used.

This module holds only the value type and the resolver protocol so both the
market loader (which implements it from PostgreSQL) and the kernel adapter (which
consumes it) can depend on it without an import cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Protocol


@dataclass(frozen=True)
class ListingIdentity:
    """Static exchange identity of one listing."""

    listing_id: str
    exchange: str = ""
    symbol_code: str = ""
    is_st: bool = False


class SuspensionFactsResolver(Protocol):
    """Point-in-time suspension fact source (implemented by the market loader)."""

    def is_suspended_on(self, listing_id: str, day: date) -> bool:
        """Whether a suspension interval covers ``day`` (inclusive bounds)."""


class ListingIdentityResolver(Protocol):
    """Point-in-time listing identity source (implemented by the market loader)."""

    def identity_for(self, listing_id: str) -> ListingIdentity | None:
        """Exchange code and symbol code, or None when Marketdata has no row."""

    def is_st_on(self, listing_id: str, day: date) -> bool:
        """Whether a risk-warning interval covers ``day`` (inclusive bounds)."""


__all__ = ["ListingIdentity", "ListingIdentityResolver", "SuspensionFactsResolver"]
