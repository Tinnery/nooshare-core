"""UniverseDataset persistence, reader round trip and source-to-dataset chain.

Real PostgreSQL, disposable database, real Warehouse migration chain (including
``0013_universe_dataset``). The fixtures are canonical Listing rows, not mocked
DTOs, so the Source Adapter's predicate, the Builder's exclusions, the Writer's
transaction and the Reader's re-verification all run on the production path.

Cases are the task book's P-T01..P-T07 plus the G3 acceptance points:
build from a real source, same input -> same membership hash under a new id,
repeatable reads, duplicate id refused, tamper refused, and a mid-membership
failure that must leave no header behind.
"""

from __future__ import annotations

import uuid
from datetime import date

import psycopg
import pytest
from psycopg.types.json import Jsonb

from nooshare_core.strategy.infrastructure.universe_dataset_reader import (
    UniverseDatasetIntegrityError,
    UniverseDatasetNotFoundError,
    UniverseDatasetReader,
)
from nooshare_core.strategy.infrastructure.universe_dataset_writer import (
    UniverseDatasetConflictError,
    persist_universe_dataset,
    prepare_dataset,
)
from nooshare_core.strategy.infrastructure.universe_source import (
    read_listing_facts,
    source_fingerprint,
)
from nooshare_core.strategy.tasks.generate_universe_dataset import (
    GenerateUniverseDatasetRequest,
    generate_universe_dataset,
)
from nooshare_core.strategy.universes import catalog
from nooshare_core.strategy.universes.dataset import UniverseCoverageError, UniverseDataset
from nooshare_core.strategy.universes.membership import MembershipInterval

from tests.strategy.integration.conftest import disposable_database

START, END = date(2015, 1, 1), date(2025, 12, 31)
COMMIT = "a" * 40
DEFINITION = catalog.A_SHARE_COMMON_STOCKS

ACTIVE = str(uuid.UUID(int=1))
DELISTED = str(uuid.UUID(int=2))
NEW = str(uuid.UUID(int=3))
BJ = str(uuid.UUID(int=4))
BOND = str(uuid.UUID(int=5))
NO_DATE = str(uuid.UUID(int=6))
OUTSIDE_BEFORE = str(uuid.UUID(int=7))
OUTSIDE_AFTER = str(uuid.UUID(int=8))
DELIST_ON_START = str(uuid.UUID(int=9))
POISON = str(uuid.UUID(int=10))


@pytest.fixture(scope="module")
def warehouse_db():
    with disposable_database(indicators=False) as url:
        _seed_listings(url)
        yield url


def _seed_listings(url: str) -> None:
    rows = [
        (ACTIVE, "sh", "600001", "stock", date(2010, 1, 4), None),
        (DELISTED, "sz", "000002", "stock", date(2012, 3, 1), date(2018, 6, 15)),
        (NEW, "sz", "300003", "stock", date(2023, 5, 10), None),
        (BJ, "bj", "830004", "stock", date(2010, 1, 4), None),
        (BOND, "sh", "110005", "bond", date(2010, 1, 4), None),
        (NO_DATE, "sh", "600006", "stock", None, None),
        (OUTSIDE_BEFORE, "sh", "600007", "stock", date(2000, 1, 4), date(2010, 12, 31)),
        (OUTSIDE_AFTER, "sh", "600008", "stock", date(2026, 6, 1), None),
        (DELIST_ON_START, "sh", "600009", "stock", date(2010, 1, 4), date(2015, 1, 1)),
    ]
    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO market.listing (
                    listing_id, exchange_code, symbol_code, asset_class,
                    list_date, delist_date
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                [(uuid.UUID(row[0]), *row[1:]) for row in rows],
            )
        conn.commit()


def _build(url: str, dataset_id: str | None = None, **overrides):
    values = {
        "definition_id": DEFINITION.definition_id,
        "start_date": START,
        "end_date": END,
        "db_url": url,
        "dataset_id": dataset_id,
        "strategy_repo_commit_hash": COMMIT,
    }
    values.update(overrides)
    return generate_universe_dataset(GenerateUniverseDatasetRequest(**values))


def _interval_rows(url: str, dataset_id: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT listing_id, valid_from, valid_to_exclusive
            FROM strategy_lab.universe_membership
            WHERE universe_dataset_id = %s
            ORDER BY listing_id, valid_from
            """,
            (uuid.UUID(dataset_id),),
        ).fetchall()


# --- P-T01 / source chain --------------------------------------------------


def test_the_real_source_predicate_selects_the_expected_rows(warehouse_db):
    fact_set = read_listing_facts(warehouse_db, START, END)
    listing_ids = {fact.listing_id for fact in fact_set.facts}

    assert listing_ids == {
        ACTIVE,
        DELISTED,
        NEW,
        BJ,
        BOND,
        NO_DATE,
        DELIST_ON_START,
    }
    assert OUTSIDE_BEFORE not in listing_ids  # delisted before the window
    assert OUTSIDE_AFTER not in listing_ids  # listed after the window
    assert fact_set.fingerprint["row_count"] == 7
    assert len(fact_set.fingerprint["content_hash"]) == 64
    assert fact_set.fingerprint["requested_start"] == START.isoformat()
    assert fact_set.fingerprint["requested_end"] == END.isoformat()


def test_a_build_publishes_header_and_membership_together(warehouse_db):
    result = _build(warehouse_db)

    with psycopg.connect(warehouse_db) as conn:
        header = conn.execute(
            """
            SELECT definition_id, definition_version, definition_sha256,
                   start_date, end_date, temporal_semantics,
                   membership_content_hash, member_interval_count,
                   distinct_listing_count, builder_semantics_version,
                   exclusion_summary, source_fingerprints,
                   strategy_repo_commit_hash
            FROM strategy_lab.universe_dataset
            WHERE universe_dataset_id = %s
            """,
            (uuid.UUID(result.universe_dataset_id),),
        ).fetchone()

    assert header is not None
    assert header[0] == DEFINITION.definition_id
    assert header[1] == DEFINITION.version
    assert header[2] == DEFINITION.definition_sha256()
    assert header[3:5] == (START, END)
    assert header[5] == "valid_time"
    assert header[6] == result.membership_content_hash
    assert header[7] == 4
    assert header[8] == 4
    assert header[9] == "1"
    assert header[10] == {
        "asset_class_not_in_definition": 1,
        "exchange_not_in_definition": 1,
        "missing_list_date": 1,
    }
    assert header[11][0]["row_count"] == 7
    assert header[12] == COMMIT

    rows = _interval_rows(warehouse_db, result.universe_dataset_id)
    assert [row[0] for row in rows] == sorted(
        [uuid.UUID(ACTIVE), uuid.UUID(DELISTED), uuid.UUID(NEW), uuid.UUID(DELIST_ON_START)]
    )
    by_listing = {str(row[0]): (row[1], row[2]) for row in rows}
    assert by_listing[ACTIVE] == (date(2015, 1, 1), date(2026, 1, 1))
    assert by_listing[DELISTED] == (date(2015, 1, 1), date(2018, 6, 16))
    assert by_listing[NEW] == (date(2023, 5, 10), date(2026, 1, 1))
    assert by_listing[DELIST_ON_START] == (date(2015, 1, 1), date(2015, 1, 2))

    assert result.member_interval_count == len(rows) == 4
    assert result.distinct_listing_count == 4
    assert result.considered_listing_count == 7
    assert result.exclusion_summary == {
        "asset_class_not_in_definition": 1,
        "exchange_not_in_definition": 1,
        "missing_list_date": 1,
    }


# --- G3: same source, new identity -----------------------------------------


def test_the_same_source_twice_shares_the_content_hash_but_not_the_id(warehouse_db):
    first = _build(warehouse_db)
    second = _build(warehouse_db)

    assert first.universe_dataset_id != second.universe_dataset_id
    assert first.membership_content_hash == second.membership_content_hash
    assert first.member_interval_count == second.member_interval_count
    assert first.distinct_listing_count == second.distinct_listing_count
    assert first.definition_sha256 == second.definition_sha256
    assert (
        first.source_fingerprints[0]["content_hash"]
        == second.source_fingerprints[0]["content_hash"]
    )
    assert first.source_fingerprints[0]["read_at"] != second.source_fingerprints[0]["read_at"]


# --- P-T04: reader round trip ----------------------------------------------


def test_the_reader_reproduces_the_published_dataset_and_caches_it(warehouse_db):
    result = _build(warehouse_db)
    reader = UniverseDatasetReader(warehouse_db)

    dataset = reader.get(result.universe_dataset_id)
    assert dataset.dataset_id == result.universe_dataset_id
    assert dataset.definition.definition_id == DEFINITION.definition_id
    assert dataset.membership_content_hash() == result.membership_content_hash
    assert dataset.member_interval_count == 4
    assert dataset.distinct_listing_count == 4
    assert dataset.all_listing_ids == tuple(
        sorted([ACTIVE, DELISTED, NEW, DELIST_ON_START])
    )
    assert reader.get(result.universe_dataset_id) is dataset  # cached, not re-queried

    assert reader.all_listing_ids(result.universe_dataset_id) == dataset.all_listing_ids
    assert reader.read_intervals(result.universe_dataset_id) == dataset.intervals
    assert reader.members_on(result.universe_dataset_id, date(2015, 1, 1)) == tuple(
        sorted([ACTIVE, DELISTED, DELIST_ON_START])
    )
    assert reader.members_on(result.universe_dataset_id, date(2018, 6, 15)) == tuple(
        sorted([ACTIVE, DELISTED])
    )
    assert reader.members_on(result.universe_dataset_id, date(2018, 6, 16)) == (
        ACTIVE,
    )
    assert reader.members_on(result.universe_dataset_id, date(2023, 5, 9)) == (ACTIVE,)
    assert reader.members_on(result.universe_dataset_id, date(2023, 5, 10)) == tuple(
        sorted([ACTIVE, NEW])
    )
    assert reader.contains(result.universe_dataset_id, NEW, date(2023, 5, 9)) is False
    assert reader.contains(result.universe_dataset_id, NEW, date(2023, 5, 10)) is True

    header = reader.header(result.universe_dataset_id)
    assert header.builder_semantics_version == "1"
    assert header.exclusion_summary["missing_list_date"] == 1
    assert header.strategy_repo_commit_hash == COMMIT


def test_queries_outside_the_dataset_range_are_refused_not_empty(warehouse_db):
    result = _build(warehouse_db)
    reader = UniverseDatasetReader(warehouse_db)
    with pytest.raises(UniverseCoverageError):
        reader.members_on(result.universe_dataset_id, date(2014, 12, 31))
    with pytest.raises(UniverseCoverageError):
        reader.members_on(result.universe_dataset_id, date(2026, 1, 1))


# --- P-T03: duplicate id ---------------------------------------------------


def test_republishing_the_same_dataset_id_is_refused(warehouse_db):
    dataset_id = str(uuid.uuid4())
    _build(warehouse_db, dataset_id=dataset_id)
    with pytest.raises(UniverseDatasetConflictError, match="already exists"):
        _build(warehouse_db, dataset_id=dataset_id)

    with psycopg.connect(warehouse_db) as conn:
        count = conn.execute(
            "SELECT count(*) FROM strategy_lab.universe_dataset "
            "WHERE universe_dataset_id = %s",
            (uuid.UUID(dataset_id),),
        ).fetchone()[0]
    assert count == 1


# --- P-T02: transaction rollback -------------------------------------------


def test_a_failure_while_writing_membership_leaves_no_header(warehouse_db):
    dataset_id = str(uuid.uuid4())
    intervals = (MembershipInterval(POISON, START, None),)
    fingerprint = source_fingerprint(
        (), START, END  # not persisted; writer only requires a real shape
    )
    dataset = UniverseDataset(
        dataset_id=dataset_id,
        definition=DEFINITION,
        start_date=START,
        end_date=END,
        intervals=intervals,
        source_fingerprints=(fingerprint,),
        strategy_repo_commit_hash=COMMIT,
    )
    record = prepare_dataset(
        dataset, builder_semantics_version="1", exclusion_summary={}
    )

    with psycopg.connect(warehouse_db) as conn:
        conn.execute(
            f"""
            CREATE OR REPLACE FUNCTION public.reject_poison_membership()
            RETURNS trigger LANGUAGE plpgsql AS $fn$
            BEGIN
                IF NEW.listing_id = '{POISON}'::uuid THEN
                    RAISE EXCEPTION 'poison membership';
                END IF;
                RETURN NEW;
            END;
            $fn$
            """
        )
        conn.execute(
            "CREATE TRIGGER reject_poison BEFORE INSERT "
            "ON strategy_lab.universe_membership FOR EACH ROW "
            "EXECUTE FUNCTION public.reject_poison_membership()"
        )
        conn.commit()
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="poison membership"):
            persist_universe_dataset(warehouse_db, record)
    finally:
        with psycopg.connect(warehouse_db) as conn:
            conn.execute(
                "DROP TRIGGER IF EXISTS reject_poison ON strategy_lab.universe_membership"
            )
            conn.execute("DROP FUNCTION IF EXISTS public.reject_poison_membership()")
            conn.commit()

    with psycopg.connect(warehouse_db) as conn:
        header = conn.execute(
            "SELECT 1 FROM strategy_lab.universe_dataset WHERE universe_dataset_id = %s",
            (uuid.UUID(dataset_id),),
        ).fetchone()
        members = conn.execute(
            "SELECT count(*) FROM strategy_lab.universe_membership "
            "WHERE universe_dataset_id = %s",
            (uuid.UUID(dataset_id),),
        ).fetchone()[0]
    assert header is None
    assert members == 0


# --- P-T05 / integrity failures --------------------------------------------


def _insert_header(conn, dataset_id: uuid.UUID, **overrides) -> None:
    values = {
        "definition_id": DEFINITION.definition_id,
        "definition_version": DEFINITION.version,
        "definition_sha256": DEFINITION.definition_sha256(),
        "start_date": START,
        "end_date": END,
        "temporal_semantics": "valid_time",
        "membership_content_hash": "f" * 64,
        "member_interval_count": 1,
        "distinct_listing_count": 1,
        "builder_semantics_version": "1",
        "exclusion_summary": Jsonb({}),
        "source_fingerprints": Jsonb([]),
        "strategy_repo_commit_hash": COMMIT,
    }
    values.update(overrides)
    conn.execute(
        """
        INSERT INTO strategy_lab.universe_dataset (
            universe_dataset_id, definition_id, definition_version,
            definition_sha256, start_date, end_date, temporal_semantics,
            membership_content_hash, member_interval_count,
            distinct_listing_count, builder_semantics_version,
            exclusion_summary, source_fingerprints, strategy_repo_commit_hash
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            dataset_id,
            values["definition_id"],
            values["definition_version"],
            values["definition_sha256"],
            values["start_date"],
            values["end_date"],
            values["temporal_semantics"],
            values["membership_content_hash"],
            values["member_interval_count"],
            values["distinct_listing_count"],
            values["builder_semantics_version"],
            values["exclusion_summary"],
            values["source_fingerprints"],
            values["strategy_repo_commit_hash"],
        ),
    )


def _insert_membership(conn, dataset_id: uuid.UUID, listing_id: str, **overrides) -> None:
    values = {
        "valid_from": START,
        "valid_to_exclusive": date(2020, 1, 1),
    }
    values.update(overrides)
    conn.execute(
        """
        INSERT INTO strategy_lab.universe_membership (
            universe_dataset_id, listing_id, valid_from, valid_to_exclusive
        ) VALUES (%s, %s, %s, %s)
        """,
        (
            dataset_id,
            uuid.UUID(listing_id),
            values["valid_from"],
            values["valid_to_exclusive"],
        ),
    )


def test_a_tampered_membership_hash_is_refused(warehouse_db):
    dataset_id = uuid.uuid4()
    with psycopg.connect(warehouse_db) as conn:
        _insert_header(conn, dataset_id)  # content hash deliberately wrong
        _insert_membership(conn, dataset_id, ACTIVE)
        conn.commit()

    with pytest.raises(UniverseDatasetIntegrityError, match="content hash mismatch"):
        UniverseDatasetReader(warehouse_db).get(str(dataset_id))


def test_a_header_claiming_more_intervals_than_it_has_is_refused(warehouse_db):
    dataset_id = uuid.uuid4()
    interval = MembershipInterval(ACTIVE, START, date(2020, 1, 1))
    correct_hash = UniverseDataset(
        dataset_id=str(dataset_id),
        definition=DEFINITION,
        start_date=START,
        end_date=END,
        intervals=(interval,),
        source_fingerprints=(
            {"source_product": "market.listing", "content_hash": "a" * 64},
        ),
        strategy_repo_commit_hash=COMMIT,
    ).membership_content_hash()

    with psycopg.connect(warehouse_db) as conn:
        _insert_header(
            conn,
            dataset_id,
            membership_content_hash=correct_hash,
            member_interval_count=2,
        )
        _insert_membership(conn, dataset_id, ACTIVE)
        conn.commit()

    with pytest.raises(UniverseDatasetIntegrityError, match="header claims 2"):
        UniverseDatasetReader(warehouse_db).get(str(dataset_id))


def test_a_dataset_without_membership_rows_is_refused(warehouse_db):
    dataset_id = uuid.uuid4()
    with psycopg.connect(warehouse_db) as conn:
        _insert_header(conn, dataset_id)
        conn.commit()

    with pytest.raises(UniverseDatasetIntegrityError, match="no membership rows"):
        UniverseDatasetReader(warehouse_db).get(str(dataset_id))


def test_overlapping_rows_in_the_database_are_refused_by_the_reader(warehouse_db):
    dataset_id = uuid.uuid4()
    with psycopg.connect(warehouse_db) as conn:
        _insert_header(conn, dataset_id, member_interval_count=2)
        _insert_membership(conn, dataset_id, ACTIVE, valid_from=START, valid_to_exclusive=date(2020, 1, 1))
        _insert_membership(
            conn,
            dataset_id,
            ACTIVE,
            valid_from=date(2019, 1, 1),
            valid_to_exclusive=date(2022, 1, 1),
        )
        conn.commit()

    with pytest.raises(UniverseDatasetIntegrityError, match="overlapping membership"):
        UniverseDatasetReader(warehouse_db).get(str(dataset_id))


def test_an_unknown_or_changed_definition_identity_is_refused(warehouse_db):
    dataset_id = uuid.uuid4()
    with psycopg.connect(warehouse_db) as conn:
        _insert_header(conn, dataset_id, definition_sha256="f" * 64)
        _insert_membership(conn, dataset_id, ACTIVE)
        conn.commit()
    with pytest.raises(UniverseDatasetIntegrityError, match="definition_sha256"):
        UniverseDatasetReader(warehouse_db).get(str(dataset_id))

    unknown = uuid.uuid4()
    with psycopg.connect(warehouse_db) as conn:
        _insert_header(conn, unknown, definition_id="not-in-this-checkout")
        _insert_membership(conn, unknown, ACTIVE)
        conn.commit()
    with pytest.raises(UniverseDatasetIntegrityError, match="does not provide"):
        UniverseDatasetReader(warehouse_db).get(str(unknown))


# --- P-T06 / P-T07 ---------------------------------------------------------


def test_a_missing_dataset_id_is_an_explicit_not_found(warehouse_db):
    reader = UniverseDatasetReader(warehouse_db)
    with pytest.raises(UniverseDatasetNotFoundError):
        reader.get(str(uuid.uuid4()))
    with pytest.raises(UniverseDatasetNotFoundError):
        reader.get("not-a-uuid")


def test_a_published_dataset_has_no_update_path(warehouse_db):
    result = _build(warehouse_db)
    with psycopg.connect(warehouse_db) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="immutable once published"):
            conn.execute(
                "UPDATE strategy_lab.universe_dataset SET end_date = %s "
                "WHERE universe_dataset_id = %s",
                (date(2026, 1, 1), uuid.UUID(result.universe_dataset_id)),
            )
        conn.rollback()
