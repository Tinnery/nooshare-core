"""Alembic environment for the original Warehouse DDL history.

This ledger keeps its historical version table ``public.warehouse_alembic_version``.
It manages only the schemas where Warehouse holds explicit DDL authority:
market, strategy_lab, backtest, tong, ju.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool, text

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.config import get_settings
from nooshare_core.warehouse.schema import Base
from nooshare_core.warehouse.schema.base import (
    BACKTEST_SCHEMA,
    JU_SCHEMA,
    MARKET_SCHEMA,
    STRATEGY_LAB_SCHEMA,
    TONG_SCHEMA,
)

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

postgres_config = config.attributes.get("postgres_config")
if postgres_config is not None:
    url = str(postgres_config.sqlalchemy_url())
    expected_database = postgres_config.database
elif any(key.startswith("warehouse_pg_") for key in os.environ):
    # Warehouse-native invocation (e.g. `alembic` CLI driven by warehouse_pg_*
    # environment variables): there is no core PostgresConfig here, so the
    # NOOSHARE_ENV authorization gate does not apply, but the connected
    # database is still verified against the explicitly requested target.
    warehouse_settings = get_settings()
    url = warehouse_settings.database_url
    expected_database = warehouse_settings.warehouse_pg_database
else:
    from nooshare_core.config import load_settings

    postgres_config = load_settings().postgres
    url = str(postgres_config.sqlalchemy_url())
    expected_database = postgres_config.database
config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))

target_metadata = Base.metadata
DDL_AUTHORITY_SCHEMAS = (
    MARKET_SCHEMA,
    STRATEGY_LAB_SCHEMA,
    BACKTEST_SCHEMA,
    TONG_SCHEMA,
    JU_SCHEMA,
)
VERSION_TABLE = "warehouse_alembic_version"


def include_name(name, type_, parent_names):
    if type_ == "schema":
        return name in DDL_AUTHORITY_SCHEMAS or name is None
    if type_ == "table":
        return parent_names.get("schema_name") in DDL_AUTHORITY_SCHEMAS
    return True


def include_object(obj, name, type_, reflected, compare_to):
    if type_ in ("table", "index", "constraint", "column"):
        table = getattr(obj, "table", obj)
        return getattr(table, "schema", None) in DDL_AUTHORITY_SCHEMAS
    return True


def _configure(connection=None, url=None) -> None:
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_schemas=True,
        include_name=include_name,
        include_object=include_object,
        version_table=VERSION_TABLE,
        version_table_schema="public",
    )


def run_migrations_offline() -> None:
    _configure(url=config.get_main_option("sqlalchemy.url"))
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    if isinstance(postgres_config, PostgresConfig) and not postgres_config.migration_write_is_authorized:
        raise RuntimeError(
            "Migrations require disposable test mode, or separate DDL authorization "
            "and exact target confirmation for a shared database"
        )
    connect_args = {}
    if isinstance(postgres_config, PostgresConfig) and postgres_config.connect_timeout > 0:
        connect_args["connect_timeout"] = postgres_config.connect_timeout
    engine = create_engine(
        config.get_main_option("sqlalchemy.url"),
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    try:
        with engine.connect() as connection:
            actual_database = connection.execute(text("SELECT current_database()")).scalar_one()
            if actual_database != expected_database:
                raise RuntimeError(
                    "Connected database does not match the selected migration target"
                )
            # current_database() starts an implicit read transaction; close it
            # before Alembic opens the migration transaction.
            connection.rollback()
            _configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
