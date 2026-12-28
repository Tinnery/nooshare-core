import pytest
from sqlalchemy import create_engine, text
from nooshare_data.config import StunnelConfig, PostgresConfig, RustFSConfig, Settings
from nooshare_data.schema.base import Base

# Import all schema modules to register them with Base.metadata
import nooshare_data.schema.market  # noqa: F401
import nooshare_data.schema.ju  # noqa: F401
import nooshare_data.schema.tong  # noqa: F401
import nooshare_data.schema.backtest  # noqa: F401
import nooshare_data.schema.strategy_lab  # noqa: F401
import nooshare_data.schema.finance  # noqa: F401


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
    """从环境变量加载 PG 连接配置（CI 通过 PGPASSWORD 等注入）。"""
    import os
    return PostgresConfig(
        host=os.getenv("PGHOST", "localhost"),
        port=int(os.getenv("PGPORT", "5432")),
        user=os.getenv("PGUSER", "nooshare"),
        password=os.getenv("PGPASSWORD", ""),
        database=os.getenv("PGDATABASE", "nooshare"),
    )


@pytest.fixture(scope="session")
def setup_schemas():
    """Create all schemas and tables for local testing."""
    import os
    host = os.getenv('PGHOST', '127.0.0.1')
    port = os.getenv('PGPORT', '5432')
    user = os.getenv('PGUSER', 'nooshare')
    password = os.getenv('PGPASSWORD', '')
    database = os.getenv('PGDATABASE', 'nooshare')
    
    # Connect to create schemas
    engine = create_engine(f"postgresql://{user}:{password}@{host}:{port}/{database}")
    
    # Create schemas
    schema_names = ['market', 'ju', 'tong', 'backtest', 'strategy_lab', 'finance']
    with engine.connect() as conn:
        for schema in schema_names:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        conn.commit()
    
    # Create all tables
    Base.metadata.create_all(engine)
    engine.dispose()
