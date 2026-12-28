import os
import uuid
from contextlib import contextmanager

import psycopg
from psycopg import sql
import pytest

from nooshare_data.config import PostgresConfig, StunnelConfig
from nooshare_data.schema.base import Base

# Import all schema modules to register them with Base.metadata
import nooshare_data.schema.backtest  # noqa: F401
import nooshare_data.schema.finance  # noqa: F401
import nooshare_data.schema.ju  # noqa: F401
import nooshare_data.schema.market  # noqa: F401
import nooshare_data.schema.strategy_lab  # noqa: F401
import nooshare_data.schema.tong  # noqa: F401


def local_db_tests_enabled() -> bool:
    return os.getenv("NOOSHARE_RUN_LOCAL_DB_TESTS") == "1"


def admin_config() -> PostgresConfig:
    """Connection used only to create/drop disposable prefixed test databases."""
    return PostgresConfig(
        host=os.getenv("PGHOST", "127.0.0.1"),
        port=int(os.getenv("PGPORT", "5432")),
        user=os.getenv("PGUSER", "nooshare"),
        password=os.getenv("PGPASSWORD", ""),
        database=os.getenv("NOOSHARE_TEST_ADMIN_DATABASE", "postgres"),
        connect_timeout=10,
    )


@contextmanager
def disposable_database_context(prefix: str = "nooshare_test_"):
    database_name = f"{prefix}{uuid.uuid4().hex[:12]}"
    assert database_name.startswith("nooshare_test_")
    admin = admin_config()
    with psycopg.connect(**admin.psycopg_kwargs(), autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    test_config = PostgresConfig(
        host=admin.host,
        port=admin.port,
        user=admin.user,
        password=admin.password,
        database=database_name,
        connect_timeout=10,
    )
    try:
        # Identity check before any test DDL is permitted.
        with psycopg.connect(**test_config.psycopg_kwargs()) as check:
            current = check.execute("SELECT current_database()").fetchone()[0]
            if current != database_name or not current.startswith("nooshare_test_"):
                raise RuntimeError("Disposable database identity check failed")
        yield test_config
    finally:
        with psycopg.connect(**admin.psycopg_kwargs(), autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (database_name,),
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database_name))
            )


@pytest.fixture
def stunnel_config():
    return StunnelConfig(
        host="88.151.32.6",
        port=27002,
        psk_identity="k-ci",
        psk_key="test-key-value",
        pg_sni="pg.noos.com",
    )


@pytest.fixture
def pg_config():
    """从环境变量加载 PG 连接配置（CI 通过 PGPASSWORD 等注入）。"""
    return PostgresConfig(
        host=os.getenv("PGHOST", "localhost"),
        port=int(os.getenv("PGPORT", "5432")),
        user=os.getenv("PGUSER", "nooshare"),
        password=os.getenv("PGPASSWORD", ""),
        database=os.getenv("PGDATABASE", "nooshare"),
    )


@pytest.fixture
def disposable_database():
    if not local_db_tests_enabled():
        pytest.skip("set NOOSHARE_RUN_LOCAL_DB_TESTS=1 with an isolated PostgreSQL server")
    with disposable_database_context() as config:
        yield config


@pytest.fixture
def setup_schemas(disposable_database):
    """Create all schemas and tables in an isolated disposable database."""
    from sqlalchemy import create_engine, text

    database = disposable_database
    engine = create_engine(database.sqlalchemy_url())
    schema_names = ["market", "ju", "tong", "backtest", "strategy_lab", "finance"]
    with engine.connect() as conn:
        for schema in schema_names:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        conn.commit()
    Base.metadata.create_all(engine)
    engine.dispose()
    return database
