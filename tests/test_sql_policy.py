import pytest

from nooshare_core.warehouse.executor.sql_policy import SQLPolicyError, validate_sql


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT current_database()",
        "SELECT symbol, close FROM market.daily_bar WHERE symbol = '600000' LIMIT 10",
        "WITH recent AS (SELECT 1 AS n) SELECT n FROM recent",
    ],
)
def test_read_policy_accepts_select(statement):
    result = validate_sql(statement, "read")
    assert result["statement_type"] == "SELECT"


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO market.daily_bar (symbol) VALUES ('600000')",
        "UPDATE market.daily_bar SET symbol = '600001' WHERE symbol = '600000'",
        "DELETE FROM market.daily_bar WHERE symbol = '600000'",
    ],
)
def test_write_policy_accepts_dml(statement):
    assert validate_sql(statement, "write")["statement_type"] in {"INSERT", "UPDATE", "DELETE"}


@pytest.mark.parametrize(
    ("statement", "mode", "code"),
    [
        ("SELECT 1; SELECT 2", "read", "SQL_MUST_CONTAIN_EXACTLY_ONE_STATEMENT"),
        ("SELECT 1 INTO new_table", "read", "SELECT_INTO_NOT_ALLOWED"),
        ("SELECT * FROM t FOR UPDATE", "read", "SELECT_ROW_LOCKING_NOT_ALLOWED"),
        ("UPDATE t SET x = 1 WHERE true", "read", "READ_MODE_REQUIRES_SELECT"),
        ("CREATE TABLE t (id integer)", "write", "WRITE_MODE_REQUIRES_INSERT_UPDATE_DELETE"),
        ("TRUNCATE t", "write", "WRITE_MODE_REQUIRES_INSERT_UPDATE_DELETE"),
        ("UPDATE t SET x = 1", "write", "UPDATE_DELETE_REQUIRE_WHERE"),
        ("DELETE FROM t", "write", "UPDATE_DELETE_REQUIRE_WHERE"),
        ("SELECT nextval('public.test_seq')", "read", "READ_SIDE_EFFECT_FUNCTION_NOT_ALLOWED"),
        ("SELECT setval('public.test_seq', 5)", "read", "READ_SIDE_EFFECT_FUNCTION_NOT_ALLOWED"),
        ("SELECT pg_notify('channel', 'payload')", "read", "READ_SIDE_EFFECT_FUNCTION_NOT_ALLOWED"),
        (
            "WITH removed AS (DELETE FROM t WHERE id = 1 RETURNING id) "
            "SELECT id FROM removed",
            "read",
            "DATA_MODIFYING_CTE_NOT_ALLOWED",
        ),
        (
            "WITH removed AS (DELETE FROM t WHERE id = 1 RETURNING id) "
            "UPDATE t SET x = 2 WHERE id = 2",
            "write",
            "NESTED_OR_MULTIPLE_DML_NOT_ALLOWED",
        ),
    ],
)
def test_sql_policy_rejects_unsafe_statements(statement, mode, code):
    with pytest.raises(SQLPolicyError) as error:
        validate_sql(statement, mode)
    assert error.value.code == code


def test_sql_policy_rejects_empty_and_oversize_sql():
    with pytest.raises(SQLPolicyError, match="SQL_EMPTY"):
        validate_sql("  ", "read")
    with pytest.raises(SQLPolicyError, match="SQL_INVALID_SIZE"):
        validate_sql("SELECT '" + ("x" * (25 * 1024)) + "'", "read")
