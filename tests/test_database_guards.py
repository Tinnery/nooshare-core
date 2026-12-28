import pytest
from sqlalchemy import create_engine

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.database.engine import (
    _install_database_guards,
    _requires_persistent_ddl,
)
from nooshare_core.warehouse.database.exceptions import DatabaseConfigurationError


def _guarded_sqlite(config: PostgresConfig):
    engine = create_engine("sqlite://")
    _install_database_guards(engine, config)
    return engine


def test_primary_engine_rejects_all_non_read_statements():
    engine = _guarded_sqlite(PostgresConfig(environment="primary"))
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("CREATE TABLE blocked (id integer)")
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("DELETE FROM blocked")
    finally:
        engine.dispose()


def test_development_engine_rejects_persistent_ddl_but_allows_temp_ddl():
    engine = _guarded_sqlite(PostgresConfig(environment="dev"))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TEMP TABLE allowed_temp (id integer)")
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("CREATE TABLE blocked (id integer)")
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql(
                    "/* comment */ SELECT 1; DROP TABLE blocked"
                )
    finally:
        engine.dispose()


def test_development_ddl_authorization_requires_exact_target_confirmation():
    config = PostgresConfig(
        environment="dev",
        dev_ddl_authorized="1",
        dev_ddl_confirmation="nooshare_dev",
    )
    engine = _guarded_sqlite(config)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE allowed (id integer)")
    finally:
        engine.dispose()


def test_persistent_ddl_classifier_covers_procedural_and_batch_commands():
    assert _requires_persistent_ddl("SELECT 1; DROP TABLE target")
    assert _requires_persistent_ddl("/* comment */ ALTER TABLE target ADD COLUMN x int")
    assert _requires_persistent_ddl("DO $$ BEGIN EXECUTE 'DROP TABLE target'; END $$;")
    assert _requires_persistent_ddl("CALL maintenance_procedure()")
    assert not _requires_persistent_ddl("CREATE TEMP TABLE temp_rows (id integer)")
    assert not _requires_persistent_ddl("DROP TABLE IF EXISTS pg_temp.temp_rows")
