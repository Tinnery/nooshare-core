"""UniverseDataset migration tests: DDL, immutability, and the boundaries that matter.

Runs the real Alembic chain against a disposable PostgreSQL (skipped, never
faked, when no server is reachable). What is pinned here is not "the tables
exist" but the rules a consumer cannot re-derive later:

  * a published dataset cannot be updated (trigger), only replaced by a new id;
  * membership rows cannot outlive their dataset (FK);
  * an empty dataset, a placeholder digest, an inverted range, an empty interval
    and a bitemporal claim are all refused by the database, not just by Python;
  * the delist-day ruling survives: ``valid_to_exclusive = delist_date + 1`` makes
    the delist day itself a member day;
  * the ORM matches the migrated database, so the models are not aspirational;
  * downgrade removes exactly these objects and leaves the rest of the chain.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

UNIVERSE_TABLES = {
    "strategy_lab.universe_dataset",
    "strategy_lab.universe_membership",
}

psycopg = pytest.importorskip("psycopg")

LISTING = uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40")
HEX64 = "a" * 64
COMMIT = "b" * 40


def _admin_url(dbname: str) -> str:
    user = os.environ.get("WAREHOUSE_TEST_PG_USER", "travis")
    host = os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1")
    port = os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432")
    password = os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", "")
    auth = f"{user}:{password}" if password else user
    return f"postgresql://{auth}@{host}:{port}/{dbname}"


def _warehouse_pg_env(dbname: str) -> dict[str, str]:
    """Bridge WAREHOUSE_TEST_PG_* to the warehouse_pg_* env the alembic subprocess reads.

    Without this the subprocess falls back to the warehouse config defaults
    (travis@127.0.0.1:5432) and connects to the wrong server/role. The defaults
    here match those, so a local run without WAREHOUSE_TEST_PG_* is unchanged.
    """
    return {
        **os.environ,
        "warehouse_pg_database": dbname,
        "warehouse_pg_host": os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1"),
        "warehouse_pg_port": os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432"),
        "warehouse_pg_user": os.environ.get("WAREHOUSE_TEST_PG_USER", "travis"),
        "warehouse_pg_password": os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", ""),
    }


def _pg_available() -> bool:
    try:
        with psycopg.connect(_admin_url("postgres"), connect_timeout=3):
            return True
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


pytestmark = pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable")


def _alembic(dbname: str, *args: str) -> None:
    env = _warehouse_pg_env(dbname)
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def disposable_db():
    name = f"nooshare_universe_migtest_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    try:
        _alembic(name, "upgrade", "head")
        yield _admin_url(name)
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()


def _tables(conn) -> set[str]:
    rows = conn.execute(
        "select table_schema || '.' || table_name from information_schema.tables "
        "where table_schema in ('strategy_lab', 'backtest')"
    ).fetchall()
    return {row[0] for row in rows}


def _insert_dataset(
    conn,
    dataset_id: uuid.UUID | None = None,
    *,
    start: date = date(2015, 1, 1),
    end: date = date(2025, 12, 31),
    intervals: int = 1,
    listings: int = 1,
    definition_sha: str = HEX64,
    content_hash: str = "c" * 64,
    commit: str = COMMIT,
    temporal: str = "valid_time",
) -> uuid.UUID:
    dataset_id = dataset_id or uuid.uuid4()
    conn.execute(
        """
        INSERT INTO strategy_lab.universe_dataset (
            universe_dataset_id, definition_id, definition_version, definition_sha256,
            start_date, end_date, temporal_semantics, membership_content_hash,
            member_interval_count, distinct_listing_count, builder_semantics_version,
            exclusion_summary, source_fingerprints, strategy_repo_commit_hash
        ) VALUES (
            %s, 'a-share-common-stocks', '1', %s, %s, %s, %s, %s, %s, %s, '1',
            '{"exchange_not_in_definition": 602}'::jsonb,
            '[{"source_product": "market.listing", "row_count": 5564}]'::jsonb,
            %s
        )
        """,
        (
            dataset_id, definition_sha, start, end, temporal, content_hash,
            intervals, listings, commit,
        ),
    )
    return dataset_id


def _insert_membership(
    conn,
    dataset_id: uuid.UUID,
    listing_id: uuid.UUID = LISTING,
    valid_from: date = date(2015, 1, 1),
    valid_to_exclusive: date | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO strategy_lab.universe_membership (
            universe_dataset_id, listing_id, valid_from, valid_to_exclusive
        ) VALUES (%s, %s, %s, %s)
        """,
        (dataset_id, listing_id, valid_from, valid_to_exclusive),
    )


# --- structure -------------------------------------------------------------


def test_universe_tables_exist(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        present = _tables(conn)
    assert UNIVERSE_TABLES <= present, f"missing: {sorted(UNIVERSE_TABLES - present)}"


def test_orm_metadata_matches_the_migrated_database(disposable_db: str) -> None:
    from nooshare_core.warehouse.schema.base import Base
    from nooshare_core.warehouse.schema.strategy_lab.universe_dataset import (
        UniverseDatasetHeader,
    )
    from nooshare_core.warehouse.schema.strategy_lab.universe_membership import (
        UniverseMembershipRow,
    )

    for model in (UniverseDatasetHeader, UniverseMembershipRow):
        expected = {column.name for column in model.__table__.columns}
        with psycopg.connect(disposable_db) as conn:
            actual = {
                row[0]
                for row in conn.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema = 'strategy_lab' and table_name = %s",
                    (model.__tablename__,),
                ).fetchall()
            }
        assert actual == expected, f"{model.__tablename__}: {actual ^ expected}"
    assert Base.metadata.tables["strategy_lab.universe_dataset"] is not None


# --- immutability and referential integrity --------------------------------


def test_a_published_dataset_cannot_be_updated(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        dataset_id = _insert_dataset(conn)
        _insert_membership(conn, dataset_id)
        conn.commit()

        with pytest.raises(psycopg.errors.RaiseException, match="immutable once published"):
            conn.execute(
                "UPDATE strategy_lab.universe_dataset SET end_date = %s"
                " WHERE universe_dataset_id = %s",
                (date(2026, 1, 1), dataset_id),
            )
        conn.rollback()

        with pytest.raises(psycopg.errors.RaiseException, match="immutable once published"):
            conn.execute(
                "UPDATE strategy_lab.universe_membership SET valid_to_exclusive = %s"
                " WHERE universe_dataset_id = %s",
                (date(2020, 1, 1), dataset_id),
            )
        conn.rollback()

        # the refused updates changed nothing
        assert conn.execute(
            "SELECT end_date FROM strategy_lab.universe_dataset WHERE universe_dataset_id = %s",
            (dataset_id,),
        ).fetchone()[0] == date(2025, 12, 31)


def test_membership_cannot_outlive_its_dataset(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            _insert_membership(conn, uuid.uuid4())
        conn.rollback()


def test_deleting_a_dataset_is_not_part_of_the_contract_but_membership_follows_it(
    disposable_db: str,
) -> None:
    """Membership has no ON DELETE rule of its own: the FK keeps the pair together."""
    with psycopg.connect(disposable_db) as conn:
        dataset_id = _insert_dataset(conn)
        _insert_membership(conn, dataset_id)
        conn.commit()
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(
                "DELETE FROM strategy_lab.universe_dataset WHERE universe_dataset_id = %s",
                (dataset_id,),
            )
        conn.rollback()


# --- database-enforced rules -----------------------------------------------


def test_an_empty_dataset_is_refused(disposable_db: str) -> None:
    """两个计数各自独立受约束：区间为空、或成员数为零，都不能入库。"""
    with psycopg.connect(disposable_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="not_empty"):
            _insert_dataset(conn, intervals=0, listings=1)
        conn.rollback()

        with pytest.raises(psycopg.errors.CheckViolation, match="has_listings"):
            _insert_dataset(conn, intervals=1, listings=0)
        conn.rollback()


@pytest.mark.parametrize(
    "kwargs, constraint",
    [
        ({"definition_sha": "test-sha256"}, "definition_sha256_is_hex64"),
        ({"content_hash": "short"}, "content_hash_is_hex64"),
        ({"commit": "test-commit"}, "commit_is_real"),
        ({"temporal": "bitemporal_pit"}, "temporal_semantics_domain"),
    ],
)
def test_placeholders_and_unimplemented_claims_are_refused(
    disposable_db: str, kwargs: dict, constraint: str
) -> None:
    with psycopg.connect(disposable_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match=constraint):
            _insert_dataset(conn, **kwargs)
        conn.rollback()


def test_an_inverted_range_is_refused(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="range_sane"):
            _insert_dataset(conn, start=date(2025, 1, 1), end=date(2015, 1, 1))
        conn.rollback()


def test_an_empty_interval_is_refused(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        dataset_id = _insert_dataset(conn)
        with pytest.raises(psycopg.errors.CheckViolation, match="interval_nonempty"):
            _insert_membership(
                conn, dataset_id, valid_from=date(2020, 1, 1), valid_to_exclusive=date(2020, 1, 1)
            )
        conn.rollback()


# --- the delist-day ruling, expressed in SQL -------------------------------


def test_the_delist_day_itself_is_a_member_day(disposable_db: str) -> None:
    """裁决（2026-12-13）：delist_date 含当日 -> valid_to_exclusive = delist_date + 1。

    这里用一条真实的成员查询钉住边界：退市当日仍被选中，次日不再。
    """
    delist_date = date(2022, 8, 15)
    with psycopg.connect(disposable_db) as conn:
        dataset_id = _insert_dataset(conn)
        _insert_membership(
            conn,
            dataset_id,
            valid_from=date(2015, 1, 1),
            valid_to_exclusive=delist_date + timedelta(days=1),
        )
        conn.commit()

        def members_on(day: date) -> list:
            return conn.execute(
                "SELECT listing_id FROM strategy_lab.universe_membership "
                "WHERE universe_dataset_id = %s AND valid_from <= %s "
                "AND (valid_to_exclusive IS NULL OR %s < valid_to_exclusive)",
                (dataset_id, day, day),
            ).fetchall()

        assert members_on(delist_date) == [(LISTING,)]
        assert members_on(delist_date + timedelta(days=1)) == []
        assert members_on(date(2020, 6, 1)) == [(LISTING,)]


def test_an_open_ended_interval_covers_the_whole_range(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        dataset_id = _insert_dataset(conn)
        _insert_membership(conn, dataset_id, valid_from=date(2015, 1, 1), valid_to_exclusive=None)
        conn.commit()
        row = conn.execute(
            "SELECT count(*) FROM strategy_lab.universe_membership "
            "WHERE universe_dataset_id = %s AND valid_to_exclusive IS NULL",
            (dataset_id,),
        ).fetchone()
    assert row[0] == 1


# --- downgrade -------------------------------------------------------------


def test_downgrade_removes_exactly_the_universe_objects(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        dataset_id = _insert_dataset(conn)
        _insert_membership(conn, dataset_id)
        conn.commit()

    dbname = disposable_db.rsplit("/", 1)[-1]
    _alembic(dbname, "downgrade", "0012_evaluation_content_hash")

    with psycopg.connect(disposable_db) as conn:
        remaining = _tables(conn)
        assert not (UNIVERSE_TABLES & remaining)
        # the rest of the chain is untouched
        assert "strategy_lab.strategy_run" in remaining
        assert "strategy_lab.signal_dataset" in remaining
        assert "backtest.backtest_run" in remaining
        function_gone = conn.execute(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'strategy_lab' AND p.proname = 'reject_universe_mutation'"
        ).fetchone()[0]
    assert function_gone == 0


# --- the offline path nooshare_dev actually needs --------------------------


def _alembic_offline_sql(from_rev: str, to_rev: str) -> str:
    """Render a revision range as SQL, minus the ledger statements.

    ``nooshare_dev`` carries no ``public.warehouse_alembic_version`` table, so
    additive revisions are applied out-of-band as
    ``alembic upgrade A:B --sql | grep -v warehouse_alembic_version | psql``.
    This reproduces exactly that pipeline.
    """
    env = {**os.environ, "warehouse_pg_database": "offline_render_target"}
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", f"{from_rev}:{to_rev}", "--sql"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return "\n".join(
        line
        for line in completed.stdout.splitlines()
        if "warehouse_alembic_version" not in line
    )


def test_the_offline_sql_path_applies_and_the_trigger_still_fires() -> None:
    """Regression: offline rendering must not break the immutability trigger.

    A parameterised ``RAISE EXCEPTION '... % ...', arg`` is rendered as ``%%`` by
    ``alembic --sql``; PL/pgSQL then reads ``%%`` as a literal percent, the
    function compiles, and the failure only appears when the trigger fires
    ("too many parameters specified for RAISE"). The online-path tests above
    cannot see this, and the online path is not the one nooshare_dev uses.
    """
    script = _alembic_offline_sql(
        "0012_evaluation_content_hash", "0013_universe_dataset"
    )
    assert "%%" not in script, "offline rendering escaped a RAISE placeholder"

    name = f"nooshare_universe_offline_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(_admin_url(name), autocommit=True) as conn:
            # nooshare_dev already carries strategy_lab (earlier revisions created
            # it); this revision is additive and does not create schemas.
            conn.execute("CREATE SCHEMA IF NOT EXISTS strategy_lab")
            conn.execute(script)

        with psycopg.connect(_admin_url(name)) as conn:
            assert UNIVERSE_TABLES <= _tables(conn)
            dataset_id = _insert_dataset(conn)
            _insert_membership(conn, dataset_id)
            conn.commit()

            # the trigger must actually fire, not merely exist
            with pytest.raises(psycopg.errors.RaiseException, match="immutable once published"):
                conn.execute(
                    "UPDATE strategy_lab.universe_dataset SET end_date = %s"
                    " WHERE universe_dataset_id = %s",
                    (date(2026, 1, 1), dataset_id),
                )
            conn.rollback()
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()


def test_the_offline_downgrade_script_is_renderable() -> None:
    """The recovery path must exist as SQL too, not only as an online downgrade."""
    env = {**os.environ, "warehouse_pg_database": "offline_render_target"}
    completed = subprocess.run(
        [
            sys.executable, "-m", "alembic", "downgrade",
            "0013_universe_dataset:0012_evaluation_content_hash", "--sql",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    script = "\n".join(
        line
        for line in completed.stdout.splitlines()
        if "warehouse_alembic_version" not in line
    )
    assert "DROP TABLE IF EXISTS strategy_lab.universe_membership" in script
    assert "DROP TABLE IF EXISTS strategy_lab.universe_dataset" in script
    assert "DROP FUNCTION IF EXISTS strategy_lab.reject_universe_mutation()" in script
