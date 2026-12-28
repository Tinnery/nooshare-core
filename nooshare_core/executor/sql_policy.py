"""PostgreSQL statement policy using a permissively licensed SQL AST parser."""

from __future__ import annotations

from typing import Any

from sqlglot import exp, parse


class SQLPolicyError(ValueError):
    """A safe, caller-correctable SQL policy violation."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


WRITE_TYPES = (exp.Insert, exp.Update, exp.Delete)
READ_SIDE_EFFECT_FUNCTIONS = {
    "nextval",
    "setval",
    "pg_notify",
    "set_config",
    "pg_advisory_lock",
    "pg_advisory_lock_shared",
    "pg_advisory_xact_lock",
    "pg_advisory_xact_lock_shared",
    "pg_advisory_unlock",
    "pg_advisory_unlock_shared",
    "pg_advisory_unlock_all",
    "lo_create",
    "lo_unlink",
    "lo_import",
    "lo_export",
    "lowrite",
    "lo_truncate",
    "pg_logical_emit_message",
    "dblink_exec",
}


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    try:
        return str(node.sql_name()).lower()
    except Exception:
        return ""


def validate_sql(sql_text: str, mode: str) -> dict[str, Any]:
    if mode not in {"read", "write"}:
        raise SQLPolicyError("MODE_NOT_SUPPORTED")
    if not isinstance(sql_text, str) or not sql_text.strip():
        raise SQLPolicyError("SQL_EMPTY")
    if "\x00" in sql_text or len(sql_text.encode("utf-8")) > 24 * 1024:
        raise SQLPolicyError("SQL_INVALID_SIZE")

    try:
        statements = [item for item in parse(sql_text, read="postgres") if item is not None]
    except Exception as exc:
        raise SQLPolicyError("SQL_PARSE_ERROR") from exc
    if len(statements) != 1:
        raise SQLPolicyError("SQL_MUST_CONTAIN_EXACTLY_ONE_STATEMENT")

    statement = statements[0]
    nested_writes = [node for node in statement.find_all(*WRITE_TYPES) if node is not statement]

    if mode == "read":
        if not isinstance(statement, exp.Select):
            raise SQLPolicyError("READ_MODE_REQUIRES_SELECT")
        if statement.args.get("into") is not None:
            raise SQLPolicyError("SELECT_INTO_NOT_ALLOWED")
        if statement.args.get("locks"):
            raise SQLPolicyError("SELECT_ROW_LOCKING_NOT_ALLOWED")
        if nested_writes:
            raise SQLPolicyError("DATA_MODIFYING_CTE_NOT_ALLOWED")
        if any(
            _function_name(function) in READ_SIDE_EFFECT_FUNCTIONS
            for function in statement.find_all(exp.Func)
        ):
            raise SQLPolicyError("READ_SIDE_EFFECT_FUNCTION_NOT_ALLOWED")
        return {"statement_type": "SELECT"}

    if not isinstance(statement, WRITE_TYPES):
        raise SQLPolicyError("WRITE_MODE_REQUIRES_INSERT_UPDATE_DELETE")
    if len(nested_writes) != 0:
        # The root DML is not returned by find_all() unless it is nested.
        raise SQLPolicyError("NESTED_OR_MULTIPLE_DML_NOT_ALLOWED")
    if isinstance(statement, (exp.Update, exp.Delete)) and statement.args.get("where") is None:
        raise SQLPolicyError("UPDATE_DELETE_REQUIRE_WHERE")
    return {"statement_type": type(statement).__name__.upper()}
