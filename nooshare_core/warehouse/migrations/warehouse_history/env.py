"""Alembic environment for the original Warehouse DDL history.

This ledger keeps its historical version table ``public.warehouse_alembic_version``.
It manages only the schemas where Warehouse holds explicit DDL authority:
market, strategy_lab, backtest, tong, ju.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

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
elif any(key.startswith("warehouse_pg_") for key in os.environ):
    url = get_settings().database_url
else:
    from nooshare_core.config import load_settings

    url = str(load_settings().postgres.sqlalchemy_url())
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
    engine = create_engine(
        config.get_main_option("sqlalchemy.url"), poolclass=pool.NullPool
    )
    try:
        with engine.connect() as connection:
            _configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
