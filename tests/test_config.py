"""配置加载测试。"""

import pytest

from nooshare_core.config import StunnelConfig, PostgresConfig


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
