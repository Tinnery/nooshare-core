"""Listing Source Adapter — read the authoritative security lifecycle facts.

This module reads, it never decides. Scope (asset class, exchange) belongs to a
``UniverseDefinition``; membership belongs to ``universes.builder``. What the
adapter must get exactly right is the boundary of the rows it hands over, because
a silently omitted row is indistinguishable from a row that never existed:

  * the window predicate is inclusive on both ends — ``list_date <= end`` and
    ``delist_date >= start``. The delist day itself is a member day (user ruling
    2026-12-13, see ``universes.membership``), so a listing delisted on the start
    date is still in scope while one delisted the day before is not;
  * listings with a missing ``list_date`` are returned, not filtered out. The
    Builder reports them as ``missing_list_date`` and counts them, which is how
    the Definition's exclusion statement can be audited (G0: 25 sh/sz stocks,
    all barless). Adding ``list_date IS NULL`` to the predicate is deliberate;
    the task book's sketch would drop those rows and make the count impossible;
  * every asset class and exchange is returned. Filtering here would erase the
    evidence for ``asset_class_not_in_definition`` / ``exchange_not_in_definition``
    and turn a Definition decision into a source decision.

The connection is opened read-only. Columns are selected explicitly — no ORM is
copied into Strategy — and ``exchange_code`` / ``asset_class`` are mapped as
facts, never inferred from a symbol-code prefix.

Source fingerprints are separate from the membership content hash. The same
membership can be produced from two different snapshots of ``market.listing``,
and the dataset must keep the evidence of which snapshot it actually read:
product, fields, predicate, requested range, row count, and a SHA-256 over the
canonical rows. ``read_at`` records when the snapshot was observed; it is not
part of the content identity.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from nooshare_core.strategy.universes.builder import ListingFact
from nooshare_core.warehouse.repositories.market.listing_source import (
    SOURCE_FIELDS,
    SOURCE_PREDICATE,
    ListingSourceUnavailableError,
    read_listing_rows,
)

SOURCE_PRODUCT = "market.listing"


class UniverseSourceError(RuntimeError):
    """The authoritative Listing product could not be read."""


@dataclass(frozen=True)
class ListingFactSet:
    """The rows actually read plus the fingerprint of exactly those rows."""

    facts: tuple[ListingFact, ...]
    fingerprint: dict[str, Any]


def _canonical_row(fact: ListingFact) -> list[str | None]:
    return [
        fact.listing_id,
        fact.exchange,
        fact.asset_class,
        None if fact.list_date is None else fact.list_date.isoformat(),
        None if fact.delist_date is None else fact.delist_date.isoformat(),
    ]


def facts_content_hash(facts: tuple[ListingFact, ...]) -> str:
    """SHA-256 over the canonical, listing-id-sorted facts.

    Input order does not matter: the source query orders by listing_id, and this
    function sorts as well, so a caller that assembles facts another way cannot
    change the fingerprint of the same content.
    """
    canonical = json.dumps(
        [_canonical_row(fact) for fact in sorted(facts, key=lambda item: item.listing_id)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def source_fingerprint(
    facts: tuple[ListingFact, ...],
    start_date: date,
    end_date: date,
    *,
    read_at: datetime | None = None,
) -> dict[str, Any]:
    """Describe what was actually read: product, fields, range, rows, digest."""
    observed = read_at or datetime.now(UTC)
    return {
        "kind": "listing_source",
        "source_product": SOURCE_PRODUCT,
        "fields": list(SOURCE_FIELDS),
        "predicate": SOURCE_PREDICATE,
        "requested_start": start_date.isoformat(),
        "requested_end": end_date.isoformat(),
        "row_count": len(facts),
        "content_hash": facts_content_hash(facts),
        "read_at": observed.isoformat(),
    }


def read_listing_facts(
    db_url: str, start_date: date, end_date: date
) -> ListingFactSet:
    """Read the Listing Facts intersecting ``[start_date, end_date]`` inclusive.

    Only a read-only query is issued, on a read-only connection. A database failure is
    reported as ``UniverseSourceError`` rather than returning an empty set: an
    empty set would be published as "nothing matched", which is a different and
    much worse claim than "the source could not be read".
    """
    if start_date > end_date:
        raise ValueError(
            f"start_date {start_date} is after end_date {end_date}"
        )

    try:
        rows = read_listing_rows(db_url, start_date, end_date)
    except ListingSourceUnavailableError as exc:
        raise UniverseSourceError(str(exc)) from exc

    facts = tuple(
        ListingFact(
            listing_id=str(row[0]),
            exchange=row[1],
            asset_class=row[2],
            list_date=row[3],
            delist_date=row[4],
        )
        for row in rows
    )
    return ListingFactSet(
        facts=facts,
        fingerprint=source_fingerprint(facts, start_date, end_date),
    )


__all__ = [
    "SOURCE_FIELDS",
    "SOURCE_PREDICATE",
    "SOURCE_PRODUCT",
    "ListingFactSet",
    "UniverseSourceError",
    "facts_content_hash",
    "read_listing_facts",
    "source_fingerprint",
]
