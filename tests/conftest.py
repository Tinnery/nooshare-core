import pytest
from nooshare_data.config import StunnelConfig, PostgresConfig, RustFSConfig, Settings


@pytest.fixture
def stunnel_config():
    return StunnelConfig(
        host="88.151.32.6",
        port=27002,
        psk_identity="k-ci",
        psk_key="test-key-value",
        pg_sni="pg.noos.com",
        rustfs_sni="rustfs.noos.com",
    )


@pytest.fixture
def pg_config():
    return PostgresConfig(
        host="localhost",
        port=5432,
        user="nooshare",
        password="test",
        database="nooshare",
    )
