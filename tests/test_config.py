"""配置加载测试。"""

import pytest
from sqlalchemy import create_engine

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.database import Database, DatabaseConfigurationError


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    # Validator behavior must not depend on ambient target/authorization
    # environment variables (e.g. NOOSHARE_TEST_DATABASE exported for
    # local-DB regression runs).
    for key in (
        "NOOSHARE_ENV",
        "NOOSHARE_TEST_DATABASE",
        "PGDATABASE",
        "NOOSHARE_PRIMARY_WRITE_AUTHORIZED",
        "NOOSHARE_CONFIRM_PRIMARY_WRITE",
        "NOOSHARE_DEV_DDL_AUTHORIZED",
        "NOOSHARE_CONFIRM_DEV_DDL",
    ):
        monkeypatch.delenv(key, raising=False)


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
