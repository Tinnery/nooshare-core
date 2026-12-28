import pytest
from pydantic import ValidationError

from nooshare_core.config import (
    DEV_DATABASE,
    PRIMARY_DATABASE,
    PostgresConfig,
)


def test_dsn_uses_explicit_development_target():
    cfg = PostgresConfig(
        environment="dev",
        host="localhost",
        port=5432,
        user="nooshare",
        password="pw",
    )
    assert cfg.database == DEV_DATABASE
    assert cfg.dsn.endswith("/nooshare_dev")


def test_environment_is_required():
    with pytest.raises(ValidationError):
        PostgresConfig.model_validate({})


def test_only_two_long_lived_database_targets_are_supported():
    assert PostgresConfig(environment="dev").database == DEV_DATABASE
    assert PostgresConfig(environment="primary").database == PRIMARY_DATABASE

    for legacy_name in ("nooshare_stable", "nooshare_prod", "other"):
        with pytest.raises(ValidationError):
            PostgresConfig(environment="dev", database=legacy_name)


def test_legacy_pgdatabase_is_only_a_consistency_assertion():
    PostgresConfig(environment="dev", legacy_database=DEV_DATABASE)
    with pytest.raises(ValidationError, match="PGDATABASE conflicts"):
        PostgresConfig(environment="dev", legacy_database=PRIMARY_DATABASE)


def test_disposable_test_database_requires_explicit_nonempty_suffix():
    cfg = PostgresConfig(environment="test", database="nooshare_test_unit")
    assert cfg.database == "nooshare_test_unit"

    for invalid in ("", "nooshare_dev", "nooshare_test_"):
        with pytest.raises(ValidationError):
            PostgresConfig(environment="test", database=invalid)


def test_test_database_env_cannot_conflict_with_constructor_target():
    with pytest.raises(ValidationError):
        PostgresConfig(
            environment="test",
            database="nooshare_test_one",
            test_database="nooshare_test_two",
        )


def test_primary_write_requires_independent_authorization_and_confirmation():
    denied = PostgresConfig(environment="primary")
    assert denied.primary_write_is_authorized is False

    accepted = PostgresConfig(
        environment="primary",
        primary_write_authorized="1",
        primary_write_confirmation="nooshare",
    )
    assert accepted.primary_write_is_authorized is True


def test_development_ddl_requires_separate_confirmation():
    denied = PostgresConfig(environment="dev")
    assert denied.dev_ddl_is_authorized is False

    accepted = PostgresConfig(
        environment="dev",
        dev_ddl_authorized="1",
        dev_ddl_confirmation="nooshare_dev",
    )
    assert accepted.dev_ddl_is_authorized is True
