"""配置加载测试。"""

from nooshare_data.config import StunnelConfig, PostgresConfig


def test_stunnel_psk_line():
    cfg = StunnelConfig(psk_identity="k-ci", psk_key="abc123")
    assert cfg.psk_line == "k-ci:abc123"


def test_stunnel_defaults():
    cfg = StunnelConfig()
    assert cfg.host == "88.151.32.6"
    assert cfg.port == 27002
    assert cfg.pg_sni == "pg.noos.com"


def test_pg_dsn():
    cfg = PostgresConfig(host="localhost", port=5432, user="nooshare", password="pw", database="nooshare")
    assert cfg.dsn == "postgresql://nooshare:pw@localhost:5432/nooshare"
