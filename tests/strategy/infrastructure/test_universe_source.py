"""Universe Source Adapter — boundary, mapping and fingerprint.

The SQL itself is exercised against a real database in
``tests/infrastructure/test_universe_dataset_persistence.py``. These unit tests
pin the parts that are easy to change without noticing: the predicate must keep
NULL ``list_date`` rows (otherwise the Builder's ``missing_list_date`` count is
impossible), the delist bound is inclusive, parameters are bound in the right
order, and the fingerprint is stable under input order.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import psycopg
import pytest

from nooshare_core.warehouse.repositories.market import listing_source
from nooshare_core.strategy.infrastructure import universe_source
from nooshare_core.strategy.infrastructure.universe_source import (
    SOURCE_FIELDS,
    SOURCE_PREDICATE,
    UniverseSourceError,
    facts_content_hash,
    read_listing_facts,
    source_fingerprint,
)
from nooshare_core.strategy.universes.builder import ListingFact

L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))
READ_AT = datetime(2026, 12, 14, 8, 30, tzinfo=UTC)


def _fact(listing_id: str, **overrides) -> ListingFact:
    values = {
        "listing_id": listing_id,
        "exchange": "sh",
        "asset_class": "stock",
        "list_date": date(2010, 1, 4),
        "delist_date": None,
    }
    values.update(overrides)
    return ListingFact(**values)


# --- query contract --------------------------------------------------------


def test_the_predicate_keeps_missing_list_dates_for_exclusion_accounting():
    assert "list_date IS NULL" in listing_source._SQL
    assert "list_date IS NULL" in SOURCE_PREDICATE


def test_the_delist_bound_is_inclusive_and_parameterised():
    assert "delist_date >= %s" in listing_source._SQL
    # No date is interpolated into the SQL.
    assert "2015" not in listing_source._SQL


def test_source_fields_are_the_explicit_authoritative_columns():
    assert SOURCE_FIELDS == (
        "listing_id",
        "exchange_code",
        "asset_class",
        "list_date",
        "delist_date",
    )


# --- fingerprint -----------------------------------------------------------


def test_fingerprint_hash_is_order_independent():
    facts = (_fact(L1), _fact(L2, exchange="sz"))
    assert facts_content_hash(facts) == facts_content_hash(tuple(reversed(facts)))


def test_fingerprint_records_the_actual_read_not_a_request_label():
    facts = (_fact(L1, list_date=None, delist_date=date(2020, 5, 6)),)
    fingerprint = source_fingerprint(
        facts,
        date(2015, 1, 1),
        date(2025, 12, 31),
        read_at=READ_AT,
    )
    assert fingerprint["source_product"] == "market.listing"
    assert fingerprint["fields"] == list(SOURCE_FIELDS)
    assert fingerprint["requested_start"] == "2015-01-01"
    assert fingerprint["requested_end"] == "2025-12-31"
    assert fingerprint["row_count"] == 1
    assert len(fingerprint["content_hash"]) == 64
    assert fingerprint["read_at"] == READ_AT.isoformat()

    changed = source_fingerprint(
        (_fact(L1, list_date=None, delist_date=date(2020, 5, 7)),),
        date(2015, 1, 1),
        date(2025, 12, 31),
        read_at=READ_AT,
    )
    assert changed["content_hash"] != fingerprint["content_hash"]


# --- adapter ---------------------------------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConnection:
    def __init__(self, rows):
        self.rows = rows
        self.read_only = False
        self.executed: list[tuple[str, tuple]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params):
        self.executed.append((sql, params))
        return _FakeResult(self.rows)


def test_read_listing_facts_uses_a_read_only_connection_and_maps_columns(monkeypatch):
    connection = _FakeConnection(
        [
            (
                uuid.UUID(L1),
                "sh",
                "stock",
                date(2010, 1, 4),
                None,
            )
        ]
    )
    monkeypatch.setattr(listing_source.psycopg, "connect", lambda url: connection)

    result = read_listing_facts("postgresql://ignored", date(2015, 1, 1), date(2025, 12, 31))

    assert connection.read_only is True
    assert connection.executed[0][1] == (date(2025, 12, 31), date(2015, 1, 1))
    assert result.facts == (
        ListingFact(
            listing_id=L1,
            exchange="sh",
            asset_class="stock",
            list_date=date(2010, 1, 4),
            delist_date=None,
        ),
    )
    assert result.fingerprint["row_count"] == 1


def test_a_database_failure_is_not_reported_as_an_empty_universe(monkeypatch):
    def explode(url):
        raise psycopg.OperationalError("database is down")

    monkeypatch.setattr(listing_source.psycopg, "connect", explode)
    with pytest.raises(UniverseSourceError, match="could not read market.listing"):
        read_listing_facts("postgresql://ignored", date(2015, 1, 1), date(2025, 12, 31))
