"""Unified exception hierarchy for the generic PostgreSQL access layer."""

from __future__ import annotations


class DatabaseError(Exception):
    """Base class for all database access failures."""

    def __init__(self, message: str, *, sqlstate: str | None = None):
        super().__init__(message)
        self.sqlstate = sqlstate


class DatabaseConfigurationError(DatabaseError):
    """Invalid or incomplete database configuration."""


class DatabaseConnectionError(DatabaseError):
    """The database could not be reached or the connection was lost."""


class DatabaseQueryError(DatabaseError):
    """A SQL statement failed to execute."""


class DatabaseIntegrityError(DatabaseQueryError):
    """A statement violated a database integrity constraint."""


class ReadOnlyQueryError(DatabaseQueryError):
    """A mutating or otherwise non-read-only statement was used with a read API."""


class TransactionError(DatabaseError):
    """A transaction could not be started, committed, or rolled back."""


def translate_database_error(exc: Exception) -> DatabaseError:
    """Translate SQLAlchemy/psycopg exceptions into the public exception hierarchy.

    Messages intentionally avoid connection strings, bound parameter values and
    credentials.  The original exception remains available through ``__cause__``.
    """
    try:
        from sqlalchemy import exc as sa_exc
    except Exception:  # pragma: no cover - sqlalchemy is a hard dependency
        sa_exc = None

    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(exc, "sqlstate", None)
    suffix = f" (SQLSTATE {sqlstate})" if sqlstate else ""

    if sa_exc is not None and isinstance(exc, sa_exc.IntegrityError):
        return DatabaseIntegrityError(
            f"Database integrity constraint violated{suffix}", sqlstate=sqlstate
        )
    if sa_exc is not None and isinstance(
        exc,
        (
            sa_exc.OperationalError,
            sa_exc.InterfaceError,
            sa_exc.DisconnectionError,
            sa_exc.TimeoutError,
        ),
    ):
        return DatabaseConnectionError(f"PostgreSQL connection failed{suffix}", sqlstate=sqlstate)
    if sa_exc is not None and isinstance(exc, sa_exc.SQLAlchemyError):
        return DatabaseQueryError(f"PostgreSQL statement failed{suffix}", sqlstate=sqlstate)

    return DatabaseError(f"PostgreSQL operation failed{suffix}", sqlstate=sqlstate)
