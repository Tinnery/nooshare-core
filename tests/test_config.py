"""配置加载测试。"""

from nooshare_core.config import PostgresConfig


def test_pg_dsn():
    cfg = PostgresConfig(host="localhost", port=5432, user="nooshare", password="pw", database="nooshare")
    assert cfg.dsn == "postgresql://nooshare:pw@localhost:5432/nooshare"


def test_pg_password_from_libpq_environment(monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "test-only-secret")
    cfg = PostgresConfig()
    assert cfg.password == "test-only-secret"
    assert cfg.psycopg_kwargs()["password"] == "test-only-secret"
