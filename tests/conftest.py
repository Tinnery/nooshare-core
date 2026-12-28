import os
import uuid
from contextlib import contextmanager

import psycopg
from psycopg import sql
import pytest

# Unit tests import configuration without relying on a host-level default.
# Database lifecycle tests construct an explicit nooshare_test_* target below.
os.environ.setdefault("NOOSHARE_ENV", "dev")
os.environ.setdefault("PGHOST", "localhost")
os.environ.setdefault("PGPORT", "5432")
os.environ.setdefault("PGUSER", "postgres")

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.database import create_db_engine
from nooshare_core.warehouse.schema.base import Base

# Import all schema modules to register them with Base.metadata
import nooshare_core.warehouse.schema.backtest  # noqa: F401
import nooshare_core.warehouse.schema.finance  # noqa: F401
import nooshare_core.warehouse.schema.ju  # noqa: F401
import nooshare_core.warehouse.schema.market  # noqa: F401
import nooshare_core.warehouse.schema.strategy_lab  # noqa: F401
import nooshare_core.warehouse.schema.tong  # noqa: F401


def local_db_tests_enabled() -> bool:
    return os.getenv("NOOSHARE_RUN_LOCAL_DB_TESTS") == "1"


def admin_connection_kwargs() -> dict:
    """Test-only control connection used solely to create/drop disposable DBs."""
    admin_database = os.getenv("NOOSHARE_TEST_ADMIN_DATABASE", "postgres")
    if admin_database != "postgres":
        raise RuntimeError("test database administration must use the PostgreSQL maintenance database")
    return {
        "host": os.getenv("PGHOST", "localhost"),
        "port": int(os.getenv("PGPORT", "5432")),
        "user": os.getenv("PGUSER", "nooshare"),
        "password": os.getenv("PGPASSWORD") or None,
        "dbname": admin_database,
        "connect_timeout": 10,
    }


@contextmanager
def disposable_database_context():
    database_name = f"nooshare_test_{uuid.uuid4().hex[:12]}"
    admin_kwargs = admin_connection_kwargs()
    with psycopg.connect(**admin_kwargs, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))

    test_config = PostgresConfig(
        environment="test",
        host=admin_kwargs["host"],
        port=admin_kwargs["port"],
        user=admin_kwargs["user"],
        password=admin_kwargs["password"] or "",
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
        with psycopg.connect(**admin_kwargs, autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (database_name,),
            )
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database_name))
            )


@pytest.fixture
def pg_config(disposable_database):
    """Compatibility fixture that now always points at a disposable test DB."""
    return disposable_database


@pytest.fixture
def disposable_database():
    if not local_db_tests_enabled():
        pytest.skip("set NOOSHARE_RUN_LOCAL_DB_TESTS=1 with an isolated PostgreSQL server")
    with disposable_database_context() as config:
        yield config


@pytest.fixture
def setup_schemas(disposable_database):
    """Create all schemas and tables in an isolated disposable database."""
    database = disposable_database
    engine = create_db_engine(database)
    schema_names = sorted(
        {table.schema for table in Base.metadata.tables.values() if table.schema}
    )
    try:
        with engine.begin() as conn:
            for schema in schema_names:
                conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    return database
