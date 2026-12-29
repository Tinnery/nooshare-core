"""Warehouse API database wiring stays on Core's guarded engine factory."""

from types import SimpleNamespace

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.api import deps


def test_api_engine_uses_canonical_postgres_config(monkeypatch):
    monkeypatch.setenv("NOOSHARE_ENV", "primary")
    monkeypatch.delenv("NOOSHARE_TEST_DATABASE", raising=False)
    config = PostgresConfig()
    expected_engine = object()
    expected_factory = object()
    captured = {}

    def fake_create_db_engine(received_config, *, pool_pre_ping):
        captured["config"] = received_config
        captured["pool_pre_ping"] = pool_pre_ping
        return expected_engine

    def fake_sessionmaker(*, bind, autocommit, autoflush):
        captured["bind"] = bind
        captured["autocommit"] = autocommit
        captured["autoflush"] = autoflush
        return expected_factory

    monkeypatch.setattr(
        deps,
        "load_settings",
        lambda: SimpleNamespace(postgres=config),
    )
    monkeypatch.setattr(deps, "create_db_engine", fake_create_db_engine)
    monkeypatch.setattr(deps, "sessionmaker", fake_sessionmaker)
    deps._get_session_factory.cache_clear()
    try:
        assert deps._get_session_factory() is expected_factory
        assert captured == {
            "config": config,
            "pool_pre_ping": True,
            "bind": expected_engine,
            "autocommit": False,
            "autoflush": False,
        }
    finally:
        deps._get_session_factory.cache_clear()


def test_warehouse_runtime_settings_do_not_duplicate_database_target():
    from nooshare_core.warehouse.config import Settings

    settings = Settings()
    assert not hasattr(settings, "database_url")
    assert not hasattr(settings, "warehouse_pg_database")
    assert not hasattr(settings, "warehouse_pg_host")
    assert not hasattr(settings, "warehouse_pg_user")
