import nooshare_core.warehouse.executor.request_execution as executor
from nooshare_core.warehouse.executor.request_execution import (
    PROBE_SQL_MARKER,
    execute_request,
    validate_request,
)


class FakeCursor:
    def __init__(self):
        self.row = None
        self.statements = []
        self.table_exists = False
        self.rows = {}

    def execute(self, sql, params=None, prepare=None):
        normalized = " ".join(sql.split())
        self.statements.append((normalized, params))
        if "FROM pg_roles AS role" in sql:
            self.row = {
                "database": "nooshare_dev",
                "current_user": "nooshare",
                "session_user": "nooshare",
                "server_version": "18.1",
                "transaction_read_only": "off",
                "superuser": False,
                "bypass_row_security": False,
            }
        elif normalized.startswith("CREATE TEMP TABLE"):
            self.table_exists = True
        elif normalized.startswith("INSERT INTO pg_temp.nooshare_rw_probe"):
            self.rows[params[0]] = params[1]
            self.row = {"request_id": params[0], "marker": params[1]}
        elif normalized.startswith("SELECT request_id::text AS request_id"):
            self.row = {"request_id": params[0], "marker": self.rows[params[0]]}
        elif normalized.startswith("DELETE FROM pg_temp.nooshare_rw_probe"):
            marker = self.rows.pop(params[0], None)
            self.row = {"request_id": params[0], "marker": marker}
        elif normalized.startswith("SELECT count(*)"):
            self.row = {"remaining_rows": len(self.rows)}
        elif normalized.startswith("DROP TABLE pg_temp.nooshare_rw_probe"):
            self.table_exists = False
        return self

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self):
        self.fake_cursor = FakeCursor()
        self.rollback_called = False
        self.commit_called = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self, row_factory=None):
        return self.fake_cursor

    def rollback(self):
        self.rollback_called = True

    def commit(self):
        self.commit_called = True


def test_temp_table_probe_runs_insert_readback_delete_and_rolls_back(monkeypatch):
    connection = FakeConnection()
    monkeypatch.setattr(executor.psycopg, "connect", lambda **kwargs: connection)
    request_id = "f4dbd651-40fb-4bdb-b4ba-20f0d47a4ba6"
    request = validate_request(
        {
            "schema_version": "nooshare-core.pg-execute.request.v1",
            "request_id": request_id,
            "mode": "probe",
            "sql": PROBE_SQL_MARKER,
            "commit": False,
        }
    )

    result = execute_request(
        {"host": "unused", "user": "nooshare", "dbname": "nooshare_dev"},
        request,
        "TEMP_TABLE_ROUNDTRIP_PROBE",
        expected_database="nooshare_dev",
    )

    assert result["status"] == "success"
    assert result["probe"]["temporary_table_created"] is True
    assert result["probe"]["inserted_rows"] == 1
    assert result["probe"]["readback_matches"] is True
    assert result["probe"]["deleted_rows"] == 1
    assert result["probe"]["remaining_rows_before_drop"] == 0
    assert result["probe"]["temporary_table_dropped"] is True
    assert result["probe"]["permanent_relation_writes"] == 0
    assert result["probe"]["business_rows_modified"] == 0
    assert connection.rollback_called is True
    assert connection.commit_called is False
    assert connection.fake_cursor.table_exists is False
    assert connection.fake_cursor.rows == {}
    sql = [statement for statement, _ in connection.fake_cursor.statements]
    assert any(statement.startswith("CREATE TEMP TABLE") for statement in sql)
    assert any(statement.startswith("INSERT INTO pg_temp.nooshare_rw_probe") for statement in sql)
    assert any(statement.startswith("DELETE FROM pg_temp.nooshare_rw_probe") for statement in sql)


