"""Alembic migration lifecycle tests for both preserved histories.

The warehouse history and the finance history keep independent ledgers:
``public.warehouse_alembic_version`` and
``public.nooshare_core_alembic_version``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.migration import (
    HISTORY_SCRIPT_LOCATIONS,
    HISTORY_VERSION_TABLES,
    MigrationManager,
    UnifiedMigrationManager,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.integration_local


def _finance_manager(database) -> MigrationManager:
    return MigrationManager(database, history="finance")


def _create_compatible_balance_sheet(conn) -> None:
    conn.execute(
        """
        CREATE TABLE finance.balance_sheet (
            code VARCHAR(12) NOT NULL,
            report_date DATE NOT NULL,
            pub_date DATE,
            total_assets NUMERIC,
            current_assets NUMERIC,
            fixed_assets NUMERIC,
            cash_and_equivalents NUMERIC,
            total_liabilities NUMERIC,
            current_liabilities NUMERIC,
            long_term_liabilities NUMERIC,
            shareholders_equity NUMERIC,
            minority_interest NUMERIC,
            created_at TIMESTAMP DEFAULT now(),
            updated_at TIMESTAMP DEFAULT now(),
            CONSTRAINT pk_balance_sheet PRIMARY KEY (code, report_date)
        )
        """
    )


def test_heads_and_history_are_available_without_database():
    catalog_config = PostgresConfig(environment="test", database="nooshare_test_catalog")

    warehouse = MigrationManager(catalog_config, history="warehouse")
    assert warehouse.heads() == ["0021_core_shape_parity"]
    history = warehouse.history()
    assert history[-1]["revision"] == "0021_core_shape_parity"
    assert history[0]["is_base"] is True
    assert history[-1]["is_head"] is True

    finance = MigrationManager(catalog_config, history="finance")
    assert finance.heads() == ["0001_finance_schema"]
    finance_history = finance.history()
    assert [item["revision"] for item in finance_history] == ["0001_finance_schema"]
    assert finance_history[0]["is_base"] is True
    assert finance_history[0]["is_head"] is True

    unified = UnifiedMigrationManager(catalog_config)
    assert unified.heads("warehouse") == ["0021_core_shape_parity"]
    assert unified.heads("finance") == ["0001_finance_schema"]
    assert HISTORY_VERSION_TABLES == {
        "warehouse": "warehouse_alembic_version",
        "finance": "nooshare_core_alembic_version",
    }


def test_upgrade_downgrade_upgrade_lifecycle(disposable_database):
    assert disposable_database.database.startswith("nooshare_test_")
    manager = _finance_manager(disposable_database)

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
    assert current["version_table"] == "nooshare_core_alembic_version"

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
        ledger = conn.execute(
            "SELECT version_num FROM public.nooshare_core_alembic_version"
        ).fetchone()
        assert ledger == ("0001_finance_schema",)
        assert conn.execute(
            "SELECT to_regclass('public.warehouse_alembic_version')"
        ).fetchone()[0] is None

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


def test_upgrade_adopts_existing_compatible_table_without_overwriting(disposable_database):
    manager = _finance_manager(disposable_database)
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute("SELECT current_database()").fetchone()[0].startswith("nooshare_test_")
        conn.execute("CREATE SCHEMA finance")
        _create_compatible_balance_sheet(conn)
        conn.execute(
            "INSERT INTO finance.balance_sheet (code, report_date, total_assets) "
            "VALUES ('600000', '2024-12-31', 12345)"
        )
        conn.commit()

    manager.upgrade("head")

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute(
            "SELECT total_assets FROM finance.balance_sheet WHERE code = '600000'"
        ).fetchone()[0] == 12345
        ownership = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT table_name, created_by_migration "
                "FROM public.nooshare_core_finance_table_ownership"
            ).fetchall()
        }
        assert ownership == {
            "balance_sheet": False,
            "income_statement": True,
            "cash_flow": True,
            "quarterly_report": True,
        }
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

    # Downgrade must preserve the adopted pre-existing table and its data.
    manager.downgrade("base")
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert tables == {"balance_sheet"}
        assert conn.execute(
            "SELECT total_assets FROM finance.balance_sheet WHERE code = '600000'"
        ).fetchone()[0] == 12345
        assert conn.execute(
            "SELECT to_regclass('public.nooshare_core_finance_table_ownership')"
        ).fetchone()[0] is None


def test_upgrade_rejects_incompatible_existing_table_without_any_ddl(disposable_database):
    manager = _finance_manager(disposable_database)
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        conn.execute("CREATE SCHEMA finance")
        conn.execute("CREATE TABLE finance.balance_sheet (marker text PRIMARY KEY)")
        conn.execute("INSERT INTO finance.balance_sheet (marker) VALUES ('keep-me')")
        conn.commit()

    with pytest.raises(RuntimeError, match="incompatible|mismatch"):
        manager.upgrade("head")

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute(
            "SELECT marker FROM finance.balance_sheet"
        ).fetchone()[0] == "keep-me"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert tables == {"balance_sheet"}
        assert conn.execute(
            "SELECT to_regclass('public.nooshare_core_finance_table_ownership')"
        ).fetchone()[0] is None
        assert manager.current()["current"] is None


def test_upgrade_rejects_existing_table_with_wrong_type(disposable_database):
    manager = _finance_manager(disposable_database)
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        conn.execute("CREATE SCHEMA finance")
        _create_compatible_balance_sheet(conn)
        conn.execute(
            "ALTER TABLE finance.balance_sheet ALTER COLUMN total_assets TYPE TEXT"
        )
        conn.commit()

    with pytest.raises(RuntimeError, match="type mismatch"):
        manager.upgrade("head")

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute(
            "SELECT to_regclass('public.nooshare_core_finance_table_ownership')"
        ).fetchone()[0] is None


def test_partial_existing_tables_adopt_existing_and_create_missing(disposable_database):
    manager = _finance_manager(disposable_database)
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        conn.execute("CREATE SCHEMA finance")
        _create_compatible_balance_sheet(conn)
        conn.execute(
            "INSERT INTO finance.balance_sheet (code, report_date, total_assets) "
            "VALUES ('600000', '2024-12-31', 1)"
        )
        conn.commit()

    manager.upgrade("head")
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert tables == {
            "balance_sheet",
            "income_statement",
            "cash_flow",
            "quarterly_report",
        }
        ownership = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT table_name, created_by_migration "
                "FROM public.nooshare_core_finance_table_ownership"
            ).fetchall()
        }
        assert ownership["balance_sheet"] is False
        assert all(
            ownership[name] is True
            for name in ("income_statement", "cash_flow", "quarterly_report")
        )

    manager.downgrade("base")
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'finance' AND table_type = 'BASE TABLE'"
            ).fetchall()
        }
        assert tables == {"balance_sheet"}


def test_autogenerate_works_in_temporary_script_directory(disposable_database, tmp_path):
    manager = _finance_manager(disposable_database)
    manager.upgrade("head")
    manager.check()

    source_location = HISTORY_SCRIPT_LOCATIONS["finance"]
    temp_versions = tmp_path / "migrations"
    shutil.copytree(source_location, temp_versions)
    temporary_manager = MigrationManager(
        disposable_database, history="finance", script_location=temp_versions
    )

    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        conn.execute("CREATE TABLE finance.autogen_drift_probe (id integer PRIMARY KEY)")
        conn.commit()

    temporary_manager.autogenerate("probe drift", rev_id="test_autogen_probe")

    generated = list((temp_versions / "versions").glob("*test_autogen_probe*.py"))
    assert len(generated) == 1
    content = generated[0].read_text(encoding="utf-8")
    assert "autogen_drift_probe" in content
    assert "op.create_table" in content
    assert not list(source_location.joinpath("versions").glob("*test_autogen_probe*"))


def _run_alembic_cli(disposable_database, config_name: str, *args: str):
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
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(REPO_ROOT / config_name), *args],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        text=True,
        capture_output=True,
    )


def test_root_alembic_ini_works_through_alembic_cli(disposable_database):
    heads = _run_alembic_cli(disposable_database, "alembic.ini", "heads")
    assert "0021_core_shape_parity" in heads.stdout
    history = _run_alembic_cli(disposable_database, "alembic.ini", "history")
    assert "0020_cpo_event_evaluation" in history.stdout
    _run_alembic_cli(disposable_database, "alembic.ini", "upgrade", "head")
    current = _run_alembic_cli(disposable_database, "alembic.ini", "current")
    assert "0021_core_shape_parity" in current.stdout
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute(
            "SELECT version_num FROM public.warehouse_alembic_version"
        ).fetchone() == ("0021_core_shape_parity",)
        assert conn.execute(
            "SELECT to_regclass('public.nooshare_core_alembic_version')"
        ).fetchone()[0] is None
    _run_alembic_cli(disposable_database, "alembic.ini", "downgrade", "base")
    current = _run_alembic_cli(disposable_database, "alembic.ini", "current")
    assert "0021_core_shape_parity" not in current.stdout


def test_finance_alembic_ini_works_through_alembic_cli(disposable_database):
    heads = _run_alembic_cli(disposable_database, "alembic-finance.ini", "heads")
    assert "0001_finance_schema" in heads.stdout
    _run_alembic_cli(disposable_database, "alembic-finance.ini", "upgrade", "head")
    current = _run_alembic_cli(disposable_database, "alembic-finance.ini", "current")
    assert "0001_finance_schema" in current.stdout
    with psycopg.connect(**disposable_database.psycopg_kwargs()) as conn:
        assert conn.execute(
            "SELECT version_num FROM public.nooshare_core_alembic_version"
        ).fetchone() == ("0001_finance_schema",)
        assert conn.execute(
            "SELECT to_regclass('public.warehouse_alembic_version')"
        ).fetchone()[0] is None
    _run_alembic_cli(disposable_database, "alembic-finance.ini", "downgrade", "base")
    current = _run_alembic_cli(disposable_database, "alembic-finance.ini", "current")
    assert "0001_finance_schema" not in current.stdout
