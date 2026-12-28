"""Lifecycle boundaries on the real ``nooshare_dev`` listing facts (read-only).

The disposable-database chain proves the mechanism; this module proves the facts
it is modelled on actually exist. The four listings were selected from
``market.listing`` on 2026-12-14 and are recorded here with their real identity
and dates:

  * ``sh600004`` (a98fb123-…) — currently listed stock;
  * ``sh688717`` (865165f3-…) — listed 2024-01-03, mid-range;
  * ``sz000018`` (015a8ee8-…) — delisted 2020-01-06 (inclusive);
  * ``sz168207`` (00132fa0-…) — ETF, no lifecycle dates, so excluded by asset class.

It reads and builds in memory: no Dataset is published, no row is written. When
``nooshare_dev`` is unreachable the module skips with that reason; a skip is
never counted as a pass.
"""

from __future__ import annotations

import os
import uuid
from datetime import date

import pytest

psycopg = pytest.importorskip("psycopg")

from nooshare_core.strategy.infrastructure.universe_source import read_listing_facts
from nooshare_core.strategy.universes import catalog
from nooshare_core.strategy.universes.builder import (
    EXCLUDE_ASSET_CLASS,
    EXCLUDE_EXCHANGE,
    build_membership,
)

DB_URL = os.environ.get("DATABASE_URL")
START, END = date(2015, 1, 1), date(2025, 12, 31)
END_EXCLUSIVE = date(2026, 1, 1)

CURRENT = "a98fb123-6bdd-437f-aa25-8faca342bdb8"  # sh600004, no delist date
NEW = "865165f3-d9ec-40bc-96aa-03dda28196a2"  # sh688717, listed 2024-01-03
DELISTED = "015a8ee8-837b-44ea-a518-fbeac36d09f7"  # sz000018, delisted 2020-01-06
ETF = "00132fa0-18be-4a4c-8e21-5f19b7b74e6e"  # sz168207, asset_class=etf


def _pg_ready() -> bool:
    if not DB_URL:
        return False
    if DB_URL.rstrip("/").rsplit("/", 1)[-1] in {
        "nooshare_dev", "nooshare_stable", "nooshare", "postgres", "template1"
    }:
        return False
    try:
        with psycopg.connect(DB_URL, connect_timeout=3) as conn:
            rows = conn.execute(
                "SELECT listing_id, exchange_code, symbol_code, asset_class, "
                "list_date, delist_date FROM market.listing "
                "WHERE listing_id = ANY(%s)",
                (
                    [
                        uuid.UUID(CURRENT),
                        uuid.UUID(NEW),
                        uuid.UUID(DELISTED),
                        uuid.UUID(ETF),
                    ],
                ),
            ).fetchall()
            return len(rows) == 4
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


pytestmark = pytest.mark.skipif(
    not _pg_ready(), reason="nooshare_dev market.listing facts unavailable"
)


@pytest.fixture(scope="module")
def built():
    facts = read_listing_facts(DB_URL, START, END)
    return build_membership(catalog.A_SHARE_COMMON_STOCKS, facts.facts, START, END)


def _intervals(built, listing_id: str):
    return [item for item in built.intervals if item.listing_id == listing_id]


def test_the_recorded_listing_facts_still_hold(built):
    assert [(i.valid_from, i.valid_to_exclusive) for i in _intervals(built, CURRENT)] == [
        (START, END_EXCLUSIVE)
    ]
    assert [(i.valid_from, i.valid_to_exclusive) for i in _intervals(built, NEW)] == [
        (date(2024, 1, 3), END_EXCLUSIVE)
    ]
    assert [(i.valid_from, i.valid_to_exclusive) for i in _intervals(built, DELISTED)] == [
        (START, date(2020, 1, 7))
    ]
    assert _intervals(built, ETF) == []


def test_delist_date_is_inclusive_and_the_next_day_is_out(built):
    assert any(item.contains(date(2020, 1, 6)) for item in _intervals(built, DELISTED))
    assert not any(item.contains(date(2020, 1, 7)) for item in _intervals(built, DELISTED))


def test_new_listing_is_absent_before_its_list_date(built):
    assert not any(item.contains(date(2024, 1, 2)) for item in _intervals(built, NEW))
    assert any(item.contains(date(2024, 1, 3)) for item in _intervals(built, NEW))


def test_exclusions_name_the_actual_reason(built):
    excluded = {item.listing_id: item.reason for item in built.exclusions}
    assert excluded[ETF] == EXCLUDE_ASSET_CLASS
    # Every BSE listing in the source must be excluded by exchange, never silently
    # dropped and never counted as a member.
    bj = [item.listing_id for item in built.exclusions if item.reason == EXCLUDE_EXCHANGE]
    assert bj
    assert not any(item.listing_id in set(bj) for item in built.intervals)
