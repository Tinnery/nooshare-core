"""Alembic migration lifecycle tests (local integration, disposable PostgreSQL)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from nooshare_core.config import PostgresConfig
from nooshare_core.migration import DEFAULT_SCRIPT_LOCATION, MigrationManager

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.integration_local


def test_heads_and_history_are_available_without_database():
    manager = MigrationManager(PostgresConfig(environment="test", database="nooshare_test_catalog"))
    assert manager.heads() == ["0001_finance_schema"]
    history = manager.history()
    assert [item["revision"] for item in history] == ["0001_finance_schema"]
    assert history[0]["is_base"] is True
    assert history[0]["is_head"] is True


def test_upgrade_downgrade_upgrade_lifecycle(disposable_database):
    assert disposable_database.database.startswith("nooshare_test_")
    manager = MigrationManager(disposable_database)

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        # Identity verification before any test DDL.
        current_db = conn.execute("SELECT current_database()").fetchone()[0]
        assert current_db == disposable_database.database
        assert current_db.startswith("nooshare_test_")
        conn.execute("CREATE SCHEMA finance")
        conn.execute("CREATE SCHEMA legacy")
        conn.execute("CREATE TABLE legacy.legacy_keep (id integer PRIMARY KEY)")
        conn.execute("INSERT INTO legacy.legacy_keep (id) VALUES (42)")
        conn.commit()

    assert manager.current()["current"] is None

    manager.upgrade("head")
    current = manager.current()
    assert current["current"] == "0001_finance_schema"
    assert current["current_heads"] == ["0001_finance_schema"]

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert {
            "balance_sheet",
            "income_statement",
            "cash_flow",
            "quarterly_report",
        } <= tables
        assert conn.execute("SELECT id FROM legacy.legacy_keep").fetchone()[0] == 42
        columns = {
            row[0]: row
            for row in conn.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = 'finance' AND table_name = 'balance_sheet'"
            ).fetchall()
        }
        assert columns["code"][1] == "character varying"
        assert columns["code"][2] == "NO"
        assert columns["report_date"][2] == "NO"
        assert columns["created_at"][3] and "now()" in columns["created_at"][3]
        pk = conn.execute(
            "SELECT constraint_name FROM information_schema.table_constraints "
            "WHERE table_schema = 'finance' AND table_name = 'balance_sheet' "
            "AND constraint_type = 'PRIMARY KEY'"
        ).fetchone()
        assert pk[0] == "pk_balance_sheet"

    # ORM metadata must match the migration exactly (no autogenerate drift).
    manager.check()

    manager.downgrade("base")
    assert manager.current()["current"] is None
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        remaining = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert remaining == set()
        schemas = {
            row[0]
            for row in conn.execute(
                "SELECT schema_name FROM information_schema.schemata"
            ).fetchall()
        }
        assert "finance" in schemas
        assert "legacy" in schemas
        assert conn.execute("SELECT id FROM legacy.legacy_keep").fetchone()[0] == 42

    manager.upgrade("head")
    assert manager.current()["current"] == "0001_finance_schema"
    manager.check()


def test_upgrade_adopts_existing_table_without_overwriting(disposable_database):
    manager = MigrationManager(disposable_database)
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute("SELECT current_database()").fetchone()[0].startswith("nooshare_test_")
        conn.execute("CREATE SCHEMA finance")
        conn.execute("CREATE TABLE finance.balance_sheet (marker text PRIMARY KEY)")
        conn.execute("INSERT INTO finance.balance_sheet (marker) VALUES ('keep-me')")
        conn.commit()

    manager.upgrade("head")

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute("SELECT marker FROM finance.balance_sheet").fetchone()[0] == "keep-me"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert {
            "balance_sheet",
            "income_statement",
            "cash_flow",
            "quarterly_report",
        } <= tables


def test_autogenerate_works_in_temporary_script_directory(disposable_database, tmp_path):
    manager = MigrationManager(disposable_database)
    manager.upgrade("head")
    manager.check()

    temp_versions = tmp_path / "migrations"
    shutil.copytree(DEFAULT_SCRIPT_LOCATION, temp_versions)
    temporary_manager = MigrationManager(disposable_database, script_location=temp_versions)

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        conn.execute("CREATE TABLE finance.autogen_drift_probe (id integer PRIMARY KEY)")
        conn.commit()

    temporary_manager.autogenerate("probe drift", rev_id="test_autogen_probe")

    generated = list((temp_versions / "versions").glob("*test_autogen_probe*.py"))
    assert len(generated) == 1
    content = generated[0].read_text(encoding="utf-8")
    assert "autogen_drift_probe" in content
    assert "op.create_table" in content
    assert not list(DEFAULT_SCRIPT_LOCATION.joinpath("versions").glob("*test_autogen_probe*"))


def test_root_alembic_ini_works_through_alembic_cli(disposable_database):
    env = dict(os.environ)
    env.update(
        {
            "PGHOST": disposable_database.host,
            "PGPORT": str(disposable_database.port),
            "PGUSER": disposable_database.user,
            "PGPASSWORD": disposable_database.password,
            "NOOSHARE_ENV": "test",
            "NOOSHARE_TEST_DATABASE": disposable_database.database,
            "PGCONNECT_TIMEOUT": str(disposable_database.connect_timeout),
        }
    )
    base_command = [
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(REPO_ROOT / "alembic.ini"),
    ]

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*base_command, *args],
            cwd=REPO_ROOT,
            env=env,
            check=True,
            text=True,
            capture_output=True,
        )

    heads = run("heads")
    assert "0001_finance_schema" in heads.stdout
    history = run("history")
    assert "0001_finance_schema" in history.stdout
    run("upgrade", "head")
    current = run("current")
    assert "0001_finance_schema" in current.stdout
    run("downgrade", "base")
    current = run("current")
    assert "0001_finance_schema" not in current.stdout
