"""PostgreSQL Engine creation, lifecycle and the ``Database`` facade."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, event, inspect as sqlalchemy_inspect
from sqlalchemy.exc import SQLAlchemyError

from nooshare_core.config import PostgresConfig, load_settings

from .connection import connection_scope
from .exceptions import (
    DatabaseConfigurationError,
    DatabaseError,
    translate_database_error,
)
from .query import QueryResult, execute_read, execute_write, validate_read_sql
from .session import create_session_factory, session_scope
from .transaction import readonly_transaction, transaction_scope



def _install_primary_write_guard(engine: Engine, postgres: PostgresConfig) -> None:
    """Reject non-read SQL on the primary target unless separately authorized."""
    if postgres.environment != "primary":
        return

    @event.listens_for(engine, "before_cursor_execute")
    def guard_primary_write(connection, cursor, statement, parameters, context, executemany):
        if postgres.primary_write_is_authorized:
            return
        normalized = statement.strip().rstrip(";").strip().casefold()
        if normalized == "set transaction read only":
            return
        try:
            validate_read_sql(statement)
        except Exception as exc:
            raise DatabaseConfigurationError(
                "Writes to the primary database require separate authorization "
                "and NOOSHARE_CONFIRM_PRIMARY_WRITE=nooshare"
            ) from exc


def create_db_engine(
    config: PostgresConfig | None = None,
    *,
    echo: bool = False,
    pool_pre_ping: bool = True,
) -> Engine:
    """Create a SQLAlchemy Engine from the unified PostgreSQL configuration."""
    postgres = config or load_settings().postgres
    if not postgres.host or not postgres.database or not postgres.user:
        raise DatabaseConfigurationError("PostgreSQL host, user and database are required")
    if not (1 <= postgres.port <= 65535):
        raise DatabaseConfigurationError("PostgreSQL port must be between 1 and 65535")
    connect_args: dict[str, Any] = {}
    if postgres.connect_timeout > 0:
        connect_args["connect_timeout"] = postgres.connect_timeout
    try:
        engine = create_engine(
            postgres.sqlalchemy_url(),
            echo=echo,
            pool_pre_ping=pool_pre_ping,
            connect_args=connect_args,
        )
        _install_primary_write_guard(engine, postgres)
        return engine
    except SQLAlchemyError as exc:
        raise translate_database_error(exc) from exc


class Database:
    """Owns a PostgreSQL Engine and exposes explicit connection/session/query APIs."""

    def __init__(
        self,
        config: PostgresConfig | None = None,
        *,
        engine: Engine | None = None,
        echo: bool = False,
        pool_pre_ping: bool = True,
    ) -> None:
        self.postgres_config = config or load_settings().postgres
        self._engine = engine or create_db_engine(
            self.postgres_config, echo=echo, pool_pre_ping=pool_pre_ping
        )
        if engine is not None:
            _install_primary_write_guard(self._engine, self.postgres_config)
        self._session_factory = create_session_factory(self._engine)
        self._closed = False

    @property
    def engine(self) -> Engine:
        return self._engine

    @property
    def session_factory(self):
        return self._session_factory

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseError("Database has been closed")

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.dispose()

    def dispose(self) -> None:
        """Dispose the Engine and return all pooled connections."""
        if not self._closed:
            self._engine.dispose()
            self._closed = True

    close = dispose

    @contextmanager
    def connection(self) -> Iterator[Any]:
        self._ensure_open()
        with connection_scope(self._engine) as connection:
            yield connection

    @contextmanager
    def session(self) -> Iterator[Any]:
        self._ensure_open()
        with session_scope(self._session_factory) as session:
            yield session

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        self._ensure_open()
        with transaction_scope(self._engine) as connection:
            yield connection

    def query(self, sql: str, params: Mapping[str, Any] | None = None) -> QueryResult:
        """Run a read-only, parameterised SELECT in a READ ONLY transaction."""
        self._ensure_open()
        with readonly_transaction(self._engine) as connection:
            return execute_read(connection, sql, params)

    read = query

    def execute(self, sql: str, params: Mapping[str, Any] | None = None) -> QueryResult:
        """Run a write statement in its own transaction, committing on success."""
        self._ensure_open()
        with transaction_scope(self._engine) as connection:
            return execute_write(connection, sql, params)

    write = execute

    def health_check(self) -> bool:
        """Verify connectivity with a minimal read-only query."""
        result = self.query("SELECT 1 AS healthy")
        return result.scalar() == 1

    def inspect(self) -> dict[str, Any]:
        """Return non-sensitive database identity and schema/table metadata."""
        self._ensure_open()
        with readonly_transaction(self._engine) as connection:
            identity = execute_read(
                connection,
                """
                SELECT current_database() AS database,
                       current_user AS user_name,
                       current_setting('server_version') AS server_version
                """,
            ).first()
            inspector = sqlalchemy_inspect(connection)
            schemas = sorted(
                name
                for name in inspector.get_schema_names()
                if name not in {"information_schema", "pg_catalog"}
                and not name.startswith("pg_toast")
                and not name.startswith("pg_temp_")
            )
            tables = {
                schema: sorted(inspector.get_table_names(schema=schema)) for schema in schemas
            }
        return {
            "database": identity["database"] if identity else None,
            "user": identity["user_name"] if identity else None,
            "server_version": identity["server_version"] if identity else None,
            "schemas": schemas,
            "tables": tables,
        }
