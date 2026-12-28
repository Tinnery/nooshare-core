"""Generic, parameterised PostgreSQL access API.

Public entry points:

- ``Database`` / ``create_db_engine`` — Engine creation, lifecycle, health check and
  high-level read/write/transaction APIs.
- ``connection_scope`` / ``session_scope`` / ``transaction_scope`` /
  ``readonly_transaction`` — explicit connection, ORM session and transaction scopes.
- ``execute_read`` / ``execute_write`` / ``QueryResult`` — bound-parameter SQL execution
  with read/write separation and immutable result wrapping.
- Unified exceptions under ``DatabaseError``.
"""

from .connection import connection_scope
from .engine import Database, create_db_engine
from .exceptions import (
    DatabaseConfigurationError,
    DatabaseConnectionError,
    DatabaseError,
    DatabaseIntegrityError,
    DatabaseQueryError,
    ReadOnlyQueryError,
    TransactionError,
)
from .query import QueryResult, execute_read, execute_write, validate_read_sql
from .session import create_session_factory, session_scope
from .transaction import readonly_transaction, transaction, transaction_scope

__all__ = [
    "Database",
    "DatabaseConfigurationError",
    "DatabaseConnectionError",
    "DatabaseError",
    "DatabaseIntegrityError",
    "DatabaseQueryError",
    "QueryResult",
    "ReadOnlyQueryError",
    "TransactionError",
    "connection_scope",
    "create_db_engine",
    "create_session_factory",
    "execute_read",
    "execute_write",
    "readonly_transaction",
    "session_scope",
    "transaction",
    "transaction_scope",
    "validate_read_sql",
]
