"""strategy_run -> universe_dataset: the 0014 reference, on a disposable database.

What matters for G4 is not merely that a column exists, but that the link is
enforced by PostgreSQL:

  * a run may reference a published dataset, and the reference is joinable;
  * a run may NOT reference a dataset id that does not exist (FK), so the
    manifest cannot claim a research sample the warehouse never stored;
  * legacy static runs keep NULL — the revision is additive, not a backfill;
  * downgrade removes exactly the reference and leaves both tables intact;
  * the offline ``--sql`` path renders and applies against a disposable test database.

Skipped, never faked, when PostgreSQL is unreachable.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

psycopg = pytest.importorskip("psycopg")

HEX64 = "a" * 64
COMMIT = "b" * 40
LISTING = uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40")


def _admin_url(dbname: str) -> str:
    user = os.environ.get("WAREHOUSE_TEST_PG_USER", "travis")
    host = os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1")
    port = os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432")
    password = os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", "")
    auth = f"{user}:{password}" if password else user
    return f"postgresql://{auth}@{host}:{port}/{dbname}"


def _warehouse_pg_env(dbname: str) -> dict[str, str]:
    """Build the child-process environment for this disposable test database."""
    env = {
        **os.environ,
        "NOOSHARE_ENV": "test",
        "NOOSHARE_TEST_DATABASE": dbname,
        "PGHOST": os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1"),
        "PGPORT": os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432"),
        "PGUSER": os.environ.get("WAREHOUSE_TEST_PG_USER", "nooshare"),
        "PGPASSWORD": os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", ""),
    }
    # Do not let a legacy database name or retired parallel selector override
    # Core's single explicit target.
    env.pop("PGDATABASE", None)
    for key in tuple(env):
        if key.startswith("warehouse_pg_"):
            env.pop(key)
    return env


def _pg_available() -> bool:
    try:
        with psycopg.connect(_admin_url("postgres"), connect_timeout=3):
            return True
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


pytestmark = pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable")


def _alembic(dbname: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=_warehouse_pg_env(dbname),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def disposable_db():
    name = f"nooshare_test_core_rununiverse_mig_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    try:
        _alembic(name, "upgrade", "head")
        yield _admin_url(name), name
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()


def _insert_dataset(conn) -> uuid.UUID:
    dataset_id = uuid.uuid4()
    conn.execute(
        """
        INSERT INTO strategy_lab.universe_dataset (
            universe_dataset_id, definition_id, definition_version, definition_sha256,
            start_date, end_date, membership_content_hash, member_interval_count,
            distinct_listing_count, builder_semantics_version, source_fingerprints,
            strategy_repo_commit_hash
        ) VALUES (%s, 'a-share-common-stocks', '1', %s, '2015-01-01', '2025-12-31',
                  %s, 1, 1, '1', '[]'::jsonb, %s)
        """,
        (dataset_id, HEX64, "c" * 64, COMMIT),
    )
    conn.execute(
        """
        INSERT INTO strategy_lab.universe_membership (
            universe_dataset_id, listing_id, valid_from, valid_to_exclusive
        ) VALUES (%s, %s, '2015-01-01', NULL)
        """,
        (dataset_id, LISTING),
    )
    return dataset_id


def _insert_run(conn, run_id: str, dataset_id: uuid.UUID | None) -> None:
    conn.execute(
        """
        INSERT INTO strategy_lab.strategy_run (
            strategy_run_id, plugin_id, plugin_version, strategy_repo_commit_hash,
            plugin_artifact_sha256, contract_version, signal_dataset_schema_version,
            signal_dataset_content_hash, signal_dataset_row_count, started_at,
            universe_dataset_id
        ) VALUES (%s, 'sma-cross', '0.2.0', %s, %s, '2', 'p0.v1', %s, 0,
                  now(), %s)
        """,
        (run_id, COMMIT, HEX64, "d" * 64, dataset_id),
    )


def test_the_column_is_nullable_and_has_a_named_fk(disposable_db) -> None:
    db_url, _ = disposable_db
    with psycopg.connect(db_url) as conn:
        column = conn.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = 'strategy_lab' AND table_name = 'strategy_run' "
            "AND column_name = 'universe_dataset_id'"
        ).fetchone()
        constraint = conn.execute(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'strategy_lab.strategy_run'::regclass "
            "AND conname = 'strategy_run_universe_dataset_fk'"
        ).fetchone()
    assert column == ("uuid", "YES")
    assert constraint == ("strategy_run_universe_dataset_fk",)


def test_legacy_static_runs_keep_null(disposable_db) -> None:
    db_url, _ = disposable_db
    with psycopg.connect(db_url) as conn:
        _insert_run(conn, "srun-static", None)
        conn.commit()
        assert conn.execute(
            "SELECT universe_dataset_id FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = 'srun-static'"
        ).fetchone() == (None,)


def test_a_run_can_reference_a_published_dataset(disposable_db) -> None:
    db_url, _ = disposable_db
    with psycopg.connect(db_url) as conn:
        dataset_id = _insert_dataset(conn)
        _insert_run(conn, "srun-dataset", dataset_id)
        conn.commit()
        joined = conn.execute(
            """
            SELECT d.membership_content_hash
            FROM strategy_lab.strategy_run r
            JOIN strategy_lab.universe_dataset d
              ON d.universe_dataset_id = r.universe_dataset_id
            WHERE r.strategy_run_id = 'srun-dataset'
            """
        ).fetchone()
    assert joined == ("c" * 64,)


def test_a_run_cannot_reference_an_unknown_dataset(disposable_db) -> None:
    db_url, _ = disposable_db
    with psycopg.connect(db_url) as conn:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            _insert_run(conn, "srun-ghost", uuid.uuid4())
        conn.rollback()
        assert conn.execute(
            "SELECT count(*) FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = 'srun-ghost'"
        ).fetchone() == (0,)


def test_downgrade_removes_the_reference_and_keeps_both_tables(disposable_db) -> None:
    _, dbname = disposable_db
    _alembic(dbname, "downgrade", "0013_universe_dataset")

    with psycopg.connect(_admin_url(dbname)) as conn:
        column = conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = 'strategy_lab' AND table_name = 'strategy_run' "
            "AND column_name = 'universe_dataset_id'"
        ).fetchone()[0]
        constraint = conn.execute(
            "SELECT count(*) FROM pg_constraint "
            "WHERE conname = 'strategy_run_universe_dataset_fk'"
        ).fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_schema || '.' || table_name FROM information_schema.tables "
                "WHERE table_schema = 'strategy_lab'"
            ).fetchall()
        }
    assert column == 0 and constraint == 0
    assert {
        "strategy_lab.strategy_run",
        "strategy_lab.universe_dataset",
        "strategy_lab.universe_membership",
    } <= tables


def test_the_offline_upgrade_renders_without_placeholders_and_applies() -> None:
    """A fresh disposable DB has no ledger row, so 0014 is applied as offline SQL."""
    name = f"nooshare_test_core_rununiverse_offline_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    try:
        _alembic(name, "upgrade", "0013_universe_dataset")
        rendered = subprocess.run(
            [
                sys.executable, "-m", "alembic", "upgrade",
                "0013_universe_dataset:0014_run_universe_dataset", "--sql",
            ],
            cwd=REPO_ROOT,
            env=_warehouse_pg_env(name),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        script = "\n".join(
            line
            for line in rendered.splitlines()
            if "warehouse_alembic_version" not in line
        )
        assert "%%" not in script
        with psycopg.connect(_admin_url(name), autocommit=True) as conn:
            conn.execute(script)
            column = conn.execute(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'strategy_lab' AND table_name = 'strategy_run' "
                "AND column_name = 'universe_dataset_id'"
            ).fetchone()
        assert column == ("YES",)
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()
