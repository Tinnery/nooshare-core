"""Security contracts for explicit read-only database audit targets."""

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine

from nooshare_core.config import (
    AUDIT_DATABASES,
    DEV_DATABASE,
    EXECUTOR_DATABASES,
    PRIMARY_DATABASE,
    PostgresConfig,
    Settings,
)
from nooshare_core.warehouse.executor.issue_runner import (
    resolve_issue_target,
    validate_issue_target,
)
from nooshare_core.warehouse.executor.request_execution import (
    ExecutionError,
    validate_execution_database_target,
)
from nooshare_core.warehouse.database.engine import _install_database_guards
from nooshare_core.warehouse.database.exceptions import DatabaseConfigurationError


@pytest.mark.parametrize(
    ("database", "environment"),
    [
        ("nooshare_stable", "audit"),
        ("nooshare_validation", "audit"),
    ],
)
def test_audit_config_accepts_only_explicit_legacy_targets(database, environment):
    config = PostgresConfig(environment=environment, audit_database=database)
    assert config.database == database
    assert config.audit_database == database
    assert config.migration_write_is_authorized is False


@pytest.mark.parametrize(
    "database",
    [
        "",
        "nooshare",
        "nooshare_dev",
        "nooshare_prod",
        "nooshare_test",
        "nooshare_stable_extra",
        "not-a-database",
    ],
)
def test_audit_config_rejects_non_allowlisted_targets(database):
    with pytest.raises(ValidationError):
        PostgresConfig(environment="audit", audit_database=database)


def test_audit_config_rejects_test_database_override():
    with pytest.raises(ValidationError):
        PostgresConfig(
            environment="audit",
            audit_database="nooshare_stable",
            database="nooshare_test_temp",
        )


@pytest.mark.parametrize("environment", ["dev", "primary", "test"])
def test_non_audit_config_rejects_audit_database_override(environment):
    kwargs = {"environment": environment, "audit_database": "nooshare_stable"}
    if environment == "test":
        kwargs["database"] = "nooshare_test_unit"
    with pytest.raises(ValidationError):
        PostgresConfig(**kwargs)


def test_primary_and_dev_keep_their_single_canonical_database():
    assert PostgresConfig(environment="dev").database == DEV_DATABASE
    assert PostgresConfig(environment="primary").database == PRIMARY_DATABASE


def test_audit_targets_never_authorize_migration_writes():
    for database in AUDIT_DATABASES:
        config = PostgresConfig(environment="audit", audit_database=database)
        assert not config.primary_write_is_authorized
        assert not config.dev_ddl_is_authorized
        assert not config.migration_write_is_authorized


def test_executor_target_allowlist_is_finite():
    assert EXECUTOR_DATABASES == frozenset(
        {
            "nooshare_dev",
            "nooshare",
            "nooshare_stable",
            "nooshare_validation",
        }
    )
    for database in EXECUTOR_DATABASES:
        assert validate_execution_database_target(database) == database

    for database in ("nooshare_test_unit", "nooshare_prod", "other"):
        with pytest.raises(ExecutionError) as error:
            validate_execution_database_target(database)
        assert error.value.code == "UNSUPPORTED_DATABASE_TARGET"


@pytest.mark.parametrize(
    ("title", "environment", "database", "audit_flag"),
    [
        ("[pro-pg-audit:primary]", "primary", "nooshare", "1"),
        ("[pro-pg-audit:stable]", "audit", "nooshare_stable", "1"),
        ("[pro-pg-audit:validation]", "audit", "nooshare_validation", "1"),
        ("[pro-pg-execute] readonly dev request", "dev", "nooshare_dev", "0"),
    ],
)
def test_issue_title_runtime_environment_and_database_must_match(
    title, environment, database, audit_flag
):
    if environment == "audit":
        config = PostgresConfig(environment=environment, audit_database=database)
    else:
        config = PostgresConfig(environment=environment)

    validate_issue_target(
        title,
        {"mode": "read", "commit": False},
        config,
        audit_only_flag=audit_flag,
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": "write", "commit": False},
        {"mode": "read", "commit": True},
    ],
)
def test_audit_issue_rejects_every_non_read_only_request(payload):
    config = PostgresConfig(environment="audit", audit_database="nooshare_stable")
    with pytest.raises(ExecutionError) as error:
        validate_issue_target(
            "[pro-pg-audit:stable]",
            payload,
            config,
            audit_only_flag="1",
        )
    assert error.value.code == "AUDIT_REQUEST_MUST_BE_READ_ONLY"


def test_issue_cannot_route_to_a_different_database_than_its_title():
    config = PostgresConfig(environment="audit", audit_database="nooshare_validation")
    with pytest.raises(ExecutionError) as error:
        validate_issue_target(
            "[pro-pg-audit:stable]",
            {"mode": "read", "commit": False},
            config,
            audit_only_flag="1",
        )
    assert error.value.code == "ISSUE_DATABASE_TARGET_MISMATCH"


def test_audit_title_requires_audit_only_workflow_flag():
    config = PostgresConfig(environment="audit", audit_database="nooshare_stable")
    with pytest.raises(ExecutionError) as error:
        validate_issue_target(
            "[pro-pg-audit:stable]",
            {"mode": "read", "commit": False},
            config,
            audit_only_flag="0",
        )
    assert error.value.code == "ISSUE_AUDIT_MODE_MISMATCH"


def test_issue_title_allowlist_rejects_unregistered_targets():
    with pytest.raises(ExecutionError) as error:
        resolve_issue_target("[pro-pg-audit:prod]")
    assert error.value.code == "REQUEST_TITLE_NOT_AUTHORIZED"


def test_audit_database_engine_rejects_all_write_statements():
    config = PostgresConfig(environment="audit", audit_database="nooshare_stable")
    engine = create_engine("sqlite://")
    _install_database_guards(engine, config)
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("CREATE TABLE blocked_audit_write (id INTEGER)")
            with pytest.raises(DatabaseConfigurationError):
                connection.exec_driver_sql("INSERT INTO blocked_audit_write (id) VALUES (1)")
    finally:
        engine.dispose()


def test_audit_settings_load_through_nested_core_settings(monkeypatch):
    monkeypatch.setenv("NOOSHARE_ENV", "audit")
    monkeypatch.setenv("NOOSHARE_AUDIT_DATABASE", "nooshare_stable")
    monkeypatch.delenv("NOOSHARE_TEST_DATABASE", raising=False)
    settings = Settings(_env_file=None)
    assert settings.postgres.environment == "audit"
    assert settings.postgres.database == "nooshare_stable"
    assert settings.postgres.migration_write_is_authorized is False


def test_audit_nested_settings_reject_conflicting_test_target(monkeypatch):
    monkeypatch.setenv("NOOSHARE_ENV", "audit")
    monkeypatch.setenv("NOOSHARE_AUDIT_DATABASE", "nooshare_stable")
    monkeypatch.setenv("NOOSHARE_TEST_DATABASE", "nooshare_test_wrong")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
