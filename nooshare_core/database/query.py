"""Parameterised SQL execution and query result encapsulation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError
from sqlglot import exp, parse

from .exceptions import DatabaseQueryError, ReadOnlyQueryError, translate_database_error


@dataclass(frozen=True, slots=True)
class QueryResult:
    """Immutable wrapper around the result of a SQL statement."""

    columns: tuple[str, ...]
    rows: tuple[dict[str, Any], ...]
    rowcount: int | None = None

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def first(self) -> dict[str, Any] | None:
        return self.rows[0] if self.rows else None

    def scalar(self, default: Any = None) -> Any:
        row = self.first()
        if row is None or not self.columns:
            return default
        return row[self.columns[0]]

    def to_dicts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows]

    def mapping(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(MappingProxyType(row) for row in self.rows)


_READ_ROOTS = tuple(
    item
    for item in (
        getattr(exp, "Select", None),
        getattr(exp, "Union", None),
        getattr(exp, "Intersect", None),
        getattr(exp, "Except", None),
    )
    if item is not None
)
_WRITE_NODES = tuple(
    item
    for item in (
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Merge", None),
    )
    if item is not None
)


def validate_read_sql(sql: str) -> None:
    """Ensure a statement is a single read-only query before execution."""
    if not isinstance(sql, str) or not sql.strip():
        raise ReadOnlyQueryError("SQL statement is empty")
    if "\x00" in sql:
        raise ReadOnlyQueryError("SQL contains a NUL byte")
    try:
        statements = [item for item in parse(sql, read="postgres") if item is not None]
    except Exception as exc:
        raise ReadOnlyQueryError("SQL could not be parsed") from exc
    if len(statements) != 1:
        raise ReadOnlyQueryError("Read queries must contain exactly one statement")
    statement = statements[0]
    if not isinstance(statement, _READ_ROOTS):
        raise ReadOnlyQueryError("Read query must be a SELECT statement")
    if statement.args.get("into") is not None:
        raise ReadOnlyQueryError("SELECT INTO is not allowed in a read query")
    if statement.args.get("locks"):
        raise ReadOnlyQueryError("Row-locking SELECT is not allowed in a read query")
    if _WRITE_NODES and any(statement.find_all(*_WRITE_NODES)):
        raise ReadOnlyQueryError("Data-modifying statements are not allowed in a read query")


def _check_params(params: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, Mapping):
        raise DatabaseQueryError(
            "SQL parameters must be a mapping of bound parameter names to values"
        )
    return params


def _execute(connection: Connection, sql: str, params: Mapping[str, Any] | None) -> QueryResult:
    bound = _check_params(params)
    try:
        result = connection.execute(text(sql), bound)
        if result.returns_rows:
            columns = tuple(result.keys())
            rows = tuple(dict(row) for row in result.mappings())
            raw_rowcount = result.rowcount
            rowcount = raw_rowcount if raw_rowcount is not None and raw_rowcount >= 0 else len(rows)
            return QueryResult(columns=columns, rows=rows, rowcount=rowcount)
        raw_rowcount = result.rowcount
        rowcount = raw_rowcount if raw_rowcount is not None and raw_rowcount >= 0 else None
        return QueryResult(columns=(), rows=(), rowcount=rowcount)
    except SQLAlchemyError as exc:
        raise translate_database_error(exc) from exc


def execute_read(
    connection: Connection, sql: str, params: Mapping[str, Any] | None = None
) -> QueryResult:
    """Execute a validated read-only SQL query using bound parameters."""
    validate_read_sql(sql)
    return _execute(connection, sql, params)


def execute_write(
    connection: Connection, sql: str, params: Mapping[str, Any] | None = None
) -> QueryResult:
    """Execute a write statement using bound parameters.

    The caller owns the transaction boundary; use ``transaction``/``Database.transaction``
    or ``Database.execute`` to commit explicitly.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise DatabaseQueryError("SQL statement is empty")
    if "\x00" in sql:
        raise DatabaseQueryError("SQL contains a NUL byte")
    return _execute(connection, sql, params)
