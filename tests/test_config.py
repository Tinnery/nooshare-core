"""配置加载测试。"""

import pytest
from sqlalchemy import create_engine

from nooshare_core.config import StunnelConfig, PostgresConfig
from nooshare_core.database import Database, DatabaseConfigurationError
from nooshare_core.database.engine import _requires_persistent_ddl


def test_stunnel_psk_line():
    cfg = StunnelConfig(psk_identity="k-ci", psk_key="abc123")
    assert cfg.psk_line == "k-ci:abc123"


def test_stunnel_defaults():
    cfg = StunnelConfig()
    assert cfg.host == "88.151.32.6"
    assert cfg.port == 27002
    assert cfg.pg_sni == "pg.noos.com"


def test_pg_dsn():
    cfg = PostgresConfig(environment="primary", host="localhost", port=5432, user="nooshare", password="pw", database="nooshare")
    assert cfg.dsn == "postgresql://nooshare:pw@localhost:5432/nooshare"


def test_pg_password_from_libpq_environment(monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "test-only-secret")
    cfg = PostgresConfig(environment="dev")
    assert cfg.password == "test-only-secret"
    assert cfg.psycopg_kwargs()["password"] == "test-only-secret"


def test_database_environment_is_explicit_and_maps_to_one_target(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.delenv("NOOSHARE_ENV", raising=False)
    monkeypatch.setenv("PGDATABASE", "nooshare")
    with pytest.raises(ValidationError):
        PostgresConfig()

    assert PostgresConfig(environment="dev").database == "nooshare_dev"
    assert PostgresConfig(environment="primary").database == "nooshare"


def test_legacy_database_names_are_not_supported():
    from pydantic import ValidationError

    for legacy in ("nooshare_stable", "nooshare_prod", "nooshare_validation"):
        with pytest.raises(ValidationError):
            PostgresConfig(environment="dev", database=legacy)

    with pytest.raises(ValidationError):
        PostgresConfig(environment="test", database="nooshare_dev")

    with pytest.raises(ValidationError):
        PostgresConfig(environment="test", database="nooshare_test_")


def test_primary_write_requires_independent_authorization_and_confirmation():
    denied = PostgresConfig(environment="primary")
    assert denied.primary_write_is_authorized is False

    authorized = PostgresConfig(
        environment="primary",
        primary_write_authorized=True,
        primary_write_confirmation="nooshare",
    )
    assert authorized.primary_write_is_authorized is True

    wrong_target_confirmation = PostgresConfig(
        environment="primary",
        primary_write_authorized=True,
        primary_write_confirmation="nooshare_dev",
    )
    assert wrong_target_confirmation.primary_write_is_authorized is False


def test_primary_engine_rejects_writes_without_authorization():
    engine = create_engine("sqlite://")
    with Database(PostgresConfig(environment="primary"), engine=engine) as db:
        with db.connection() as connection:
            assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("CREATE TABLE blocked_write (id integer)")


def test_primary_engine_allows_writes_only_after_explicit_authorization():
    engine = create_engine("sqlite://")
    config = PostgresConfig(
        environment="primary",
        primary_write_authorized=True,
        primary_write_confirmation="nooshare",
    )
    with Database(config, engine=engine) as db:
        with db.connection() as connection:
            connection.exec_driver_sql("CREATE TABLE authorized_write (id integer)")


def test_dev_database_blocks_persistent_ddl_without_authorization():
    engine = create_engine("sqlite://")
    with Database(PostgresConfig(environment="dev"), engine=engine) as db:
        with db.connection() as connection:
            connection.exec_driver_sql("CREATE TEMP TABLE allowed_temp (id integer)")
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("CREATE TABLE blocked_persistent (id integer)")


def test_dev_database_allows_persistent_ddl_after_exact_authorization():
    engine = create_engine("sqlite://")
    config = PostgresConfig(
        environment="dev",
        dev_ddl_authorized=True,
        dev_ddl_confirmation="nooshare_dev",
    )
    with Database(config, engine=engine) as db:
        with db.connection() as connection:
            connection.exec_driver_sql("CREATE TABLE authorized_dev (id integer)")


def test_migration_write_authorization_covers_dev_and_disposable_test():
    assert PostgresConfig(environment="dev").migration_write_is_authorized is False
    assert PostgresConfig(
        environment="dev",
        dev_ddl_authorized=True,
        dev_ddl_confirmation="nooshare_dev",
    ).migration_write_is_authorized is True
    assert PostgresConfig(
        environment="test",
        database="nooshare_test_core",
    ).migration_write_is_authorized is True



def test_dev_ddl_guard_covers_comments_and_multi_statement_bypasses():
    assert _requires_persistent_ddl("/* comment */ DROP TABLE important_table")
    assert _requires_persistent_ddl("SELECT 1; DROP TABLE important_table")
    assert _requires_persistent_ddl(
        "DO $$ BEGIN EXECUTE 'DROP TABLE important_table'; END $$;"
    )
    assert _requires_persistent_ddl("DROP TABLE IF EXISTS _temp_unqualified")

    assert not _requires_persistent_ddl("CREATE TEMP TABLE _temp_rows (id integer)")
    assert not _requires_persistent_ddl(
        "DROP TABLE IF EXISTS pg_temp._temp_rows"
    )
