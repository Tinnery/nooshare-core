"""PostgreSQL AST-based policy for the bounded Pro DML executor."""

from __future__ import annotations

from typing import Any

from pglast import parse_sql


class SQLPolicyError(ValueError):
    """A safe, caller-correctable SQL policy violation."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


WRITE_TAGS = {"InsertStmt", "UpdateStmt", "DeleteStmt"}


def _walk_tags(value: Any):
    if isinstance(value, dict):
        tag = value.get("@")
        if isinstance(tag, str):
            yield tag
        for child in value.values():
            yield from _walk_tags(child)
    elif isinstance(value, (tuple, list)):
        for child in value:
            yield from _walk_tags(child)


def validate_sql(sql_text: str, mode: str) -> dict[str, Any]:
    if mode not in {"read", "write"}:
        raise SQLPolicyError("MODE_NOT_SUPPORTED")
    if not isinstance(sql_text, str) or not sql_text.strip():
        raise SQLPolicyError("SQL_EMPTY")
    if "\x00" in sql_text or len(sql_text.encode("utf-8")) > 24 * 1024:
        raise SQLPolicyError("SQL_INVALID_SIZE")

    try:
        statements = parse_sql(sql_text)
    except Exception as exc:
        raise SQLPolicyError("SQL_PARSE_ERROR") from exc
    if len(statements) != 1:
        raise SQLPolicyError("SQL_MUST_CONTAIN_EXACTLY_ONE_STATEMENT")

    statement = statements[0].stmt
    tree = statement(skip_none=True)
    if not isinstance(tree, dict):
        raise SQLPolicyError("SQL_AST_INVALID")
    root_tag = tree.get("@")
    tags = list(_walk_tags(tree))
    write_count = sum(tag in WRITE_TAGS for tag in tags)

    if mode == "read":
        if root_tag != "SelectStmt":
            raise SQLPolicyError("READ_MODE_REQUIRES_SELECT")
        if tree.get("intoClause") is not None:
            raise SQLPolicyError("SELECT_INTO_NOT_ALLOWED")
        if tree.get("lockingClause"):
            raise SQLPolicyError("SELECT_ROW_LOCKING_NOT_ALLOWED")
        if write_count:
            raise SQLPolicyError("DATA_MODIFYING_CTE_NOT_ALLOWED")
        return {"statement_type": "SELECT"}

    if root_tag not in WRITE_TAGS:
        raise SQLPolicyError("WRITE_MODE_REQUIRES_INSERT_UPDATE_DELETE")
    if write_count != 1:
        raise SQLPolicyError("NESTED_OR_MULTIPLE_DML_NOT_ALLOWED")
    if root_tag in {"UpdateStmt", "DeleteStmt"} and tree.get("whereClause") is None:
        raise SQLPolicyError("UPDATE_DELETE_REQUIRE_WHERE")
    return {"statement_type": root_tag.removesuffix("Stmt").upper()}
