import psycopg

from nooshare_core.warehouse.executor.issue_runner import postgres_failure_code


def test_connection_error_class_is_preserved_without_raw_message() -> None:
    secret_like_detail = "connection detail must never enter the code"
    error = psycopg.OperationalError(secret_like_detail)

    code = postgres_failure_code(error)

    assert code == "POSTGRES_OPERATIONALERROR_SQLSTATE_UNKNOWN"
    assert secret_like_detail not in code


def test_server_sqlstate_remains_visible() -> None:
    error = psycopg.errors.UndefinedTable("relation is absent")

    assert postgres_failure_code(error) == "POSTGRES_UNDEFINEDTABLE_SQLSTATE_42P01"
