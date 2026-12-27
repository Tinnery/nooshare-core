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
    return PostgresConfig(
        host="localhost",
        port=5432,
        user="nooshare",
        password="test",
        database="nooshare",
    )


@pytest.fixture(scope="session")
def setup_schemas():
    """Create all schemas and tables for local testing."""
    import os
    host = os.getenv('PG_HOST', '127.0.0.1')
    port = os.getenv('PG_PORT', '5432')
    user = os.getenv('PG_USER', 'nooshare')
    password = os.getenv('PG_PASSWORD', '')
    database = os.getenv('PG_DATABASE', 'nooshare')
    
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
