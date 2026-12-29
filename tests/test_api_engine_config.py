"""Warehouse API database wiring stays on Core's guarded engine factory."""

from types import SimpleNamespace

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.api import deps


def test_api_engine_uses_canonical_postgres_config(monkeypatch):
    config = PostgresConfig(environment="primary")
    expected_engine = object()
    captured = {}

    def fake_create_db_engine(received_config, *, pool_pre_ping):
        captured["config"] = received_config
        captured["pool_pre_ping"] = pool_pre_ping
        return expected_engine

    monkeypatch.setattr(
        deps,
        "load_settings",
        lambda: SimpleNamespace(postgres=config),
    )
    monkeypatch.setattr(deps, "create_db_engine", fake_create_db_engine)

    assert deps._create_api_engine() is expected_engine
    assert captured == {"config": config, "pool_pre_ping": True}
