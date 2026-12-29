"""Bounded PostgreSQL DML executor. Results are returned to the encrypted caller only."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from nooshare_core.config import EXECUTOR_DATABASES, EXPECTED_DATABASE, EXPECTED_USER
from nooshare_core.warehouse.executor.errors import ExecutorCodedError


MAX_RESULT_ROWS = 1000
MAX_AFFECTED_ROWS = 1000
MAX_RESULT_BYTES = 4 * 1024 * 1024

IDENTITY_SQL = """
SELECT
    current_database() AS database,
    current_user AS current_user,
    session_user AS session_user,
    current_setting('server_version') AS server_version,
    current_setting('transaction_read_only') AS transaction_read_only,
    role.rolsuper AS superuser,
    role.rolbypassrls AS bypass_row_security
FROM pg_roles AS role
WHERE role.rolname = current_user
"""


class ExecutionError(ExecutorCodedError):
    """An execution failure safe to return after encryption."""


def validate_execution_database_target(database: str) -> str:
    """Accept only the finite DEV, primary, and explicitly audited legacy targets."""
    if database not in EXECUTOR_DATABASES:
        raise ExecutionError("UNSUPPORTED_DATABASE_TARGET")
    return database


def validate_request(request: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "schema_version",
        "request_id",
        "mode",
        "sql",
        "commit",
        "commit_confirmation",
    }
    if set(request) - allowed:
        raise ExecutionError("REQUEST_HAS_UNSUPPORTED_FIELDS")
    if request.get("schema_version") != "nooshare-core.pg-execute.request.v1":
        raise ExecutionError("REQUEST_SCHEMA_UNSUPPORTED")
    try:
        request_id = str(UUID(str(request.get("request_id"))))
    except Exception as exc:
        raise ExecutionError("REQUEST_ID_INVALID") from exc

    mode = request.get("mode")
    if mode not in {"read", "write"}:
        raise ExecutionError("REQUEST_MODE_INVALID")
    sql_text = request.get("sql")
    if not isinstance(sql_text, str) or not sql_text.strip():
        raise ExecutionError("REQUEST_SQL_MISSING")
    commit = request.get("commit", False)
    if not isinstance(commit, bool):
        raise ExecutionError("REQUEST_COMMIT_MUST_BE_BOOLEAN")
    confirmation = request.get("commit_confirmation", "")
    if mode == "read" and (commit or confirmation):
        raise ExecutionError("READ_REQUEST_CANNOT_COMMIT")
    if mode == "write" and commit and confirmation != "COMMIT":
        raise ExecutionError("COMMIT_REQUIRES_EXPLICIT_CONFIRMATION")
    if mode == "write" and not commit and confirmation:
        raise ExecutionError("UNEXPECTED_COMMIT_CONFIRMATION")
    return {
        "request_id": request_id,
        "mode": mode,
        "sql": sql_text,
        "commit": commit,
    }


def _json_size(payload: dict[str, Any]) -> int:
    return len(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    )


def execute_request(
    connection_config: dict[str, Any],
    request: dict[str, Any],
    statement_type: str,
    expected_database: str = EXPECTED_DATABASE,
) -> dict[str, Any]:
    expected_database = validate_execution_database_target(expected_database)
    mode = request["mode"]
    read_only = mode == "read"
    options = (
        "-c default_transaction_read_only=on "
        "-c statement_timeout=15000 "
        "-c lock_timeout=5000 "
        "-c idle_in_transaction_session_timeout=30000"
        if read_only
        else
        "-c default_transaction_read_only=off "
        "-c statement_timeout=15000 "
        "-c lock_timeout=5000 "
        "-c idle_in_transaction_session_timeout=30000"
    )
    config = {
        **connection_config,
        "connect_timeout": 10,
        "application_name": "nooshare-core-pro-pg-executor",
        "options": options,
    }

    with psycopg.connect(**config) as connection:
        cursor = connection.cursor(row_factory=dict_row)
        cursor.execute("SET TRANSACTION READ ONLY" if read_only else "SET TRANSACTION READ WRITE")
        identity_row = cursor.execute(IDENTITY_SQL).fetchone()
        if identity_row is None:
            raise ExecutionError("DATABASE_ROLE_NOT_FOUND")
        identity = dict(identity_row)
        if identity["database"] != expected_database:
            raise ExecutionError("UNEXPECTED_DATABASE")
        if identity["current_user"] != EXPECTED_USER or identity["session_user"] != EXPECTED_USER:
            raise ExecutionError("UNEXPECTED_DATABASE_ROLE")
        if identity["superuser"] or identity["bypass_row_security"]:
            raise ExecutionError("ELEVATED_DATABASE_ROLE_REJECTED")
        if identity["transaction_read_only"] != ("on" if read_only else "off"):
            raise ExecutionError("TRANSACTION_MODE_MISMATCH")

        cursor.execute("SET LOCAL statement_timeout = '15s'")
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute(request["sql"], prepare=True)

        columns = [item.name for item in cursor.description] if cursor.description else []
        rows = cursor.fetchmany(MAX_RESULT_ROWS + 1) if columns else []
        if len(rows) > MAX_RESULT_ROWS:
            raise ExecutionError("RESULT_ROW_LIMIT_EXCEEDED")

        affected_rows = cursor.rowcount if not read_only else len(rows)
        if not read_only and (affected_rows < 0 or affected_rows > MAX_AFFECTED_ROWS):
            raise ExecutionError("AFFECTED_ROW_LIMIT_EXCEEDED")

        result = {
            "schema_version": "nooshare-core.pg-execute.result.v1",
            "request_id": request["request_id"],
            "status": "success",
            "mode": mode,
            "statement_type": statement_type,
            "identity": identity,
            "committed": bool(not read_only and request["commit"]),
            "rolled_back": bool(not read_only and not request["commit"]),
            "affected_rows": affected_rows,
            "columns": columns,
            "rows": [dict(row) for row in rows],
        }
        if _json_size(result) > MAX_RESULT_BYTES:
            raise ExecutionError("RESULT_BYTE_LIMIT_EXCEEDED")

        if not read_only and request["commit"]:
            connection.commit()
        else:
            connection.rollback()
        return result
