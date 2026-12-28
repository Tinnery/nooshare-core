"""Alembic environment for nooshare-core.

Scope: this repository's migration ledger manages the ``finance`` schema only.
The other ORM modules (market, tong, ju, backtest, strategy_lab) are read-only
contract mirrors of schemas whose physical DDL/migration authority belongs to
nooshare-warehouse, so they are excluded via include_name/include_object below.

The migration URL comes from the unified PostgresConfig (.env / PG* variables),
never from alembic.ini. An independent version table is used so this ledger does
not collide with ``public.alembic_version`` or
``public.warehouse_alembic_version``.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool, text

from nooshare_core.config import PostgresConfig, load_settings
from nooshare_core.schema import Base
from nooshare_core.schema.base import FINANCE_SCHEMA

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

postgres_config = config.attributes.get("postgres_config")
if postgres_config is None:
    postgres_config = load_settings().postgres

url = str(postgres_config.sqlalchemy_url())
# ConfigParser interpolation uses %, so escape any percent-encoded URL characters.
config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))

target_metadata = Base.metadata

# Only finance.* is physically managed by this repository's migration ledger.
DDL_AUTHORITY_SCHEMAS = (FINANCE_SCHEMA,)
VERSION_TABLE = "nooshare_core_alembic_version"


def include_name(name, type_, parent_names):
    if type_ == "schema":
        return name in DDL_AUTHORITY_SCHEMAS or name is None
    if type_ == "table":
        return parent_names.get("schema_name") in DDL_AUTHORITY_SCHEMAS
    return True


def include_object(obj, name, type_, reflected, compare_to):
    if type_ in ("table", "index", "constraint", "column"):
        table = getattr(obj, "table", obj)
        schema = getattr(table, "schema", None)
        return schema in DDL_AUTHORITY_SCHEMAS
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
    _configure(url=url)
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
        postgres_config.sqlalchemy_url(),
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    try:
        with engine.connect() as connection:
            actual_database = connection.execute(text("SELECT current_database()")).scalar_one()
            if actual_database != postgres_config.database:
                raise RuntimeError(
                    "Connected database does not match the NOOSHARE_ENV-selected target"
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
