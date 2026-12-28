"""Database access API tests (local integration, disposable PostgreSQL)."""

from __future__ import annotations

import pytest
from sqlalchemy import event, text

from nooshare_core.config import PostgresConfig
from nooshare_core.warehouse.database import (
    Database,
    DatabaseConnectionError,
    DatabaseError,
    DatabaseQueryError,
    ReadOnlyQueryError,
    create_db_engine,
    execute_read,
    execute_write,
    validate_read_sql,
)

pytestmark = pytest.mark.integration_local


def test_public_api_imports():
    assert Database is not None
    assert create_db_engine is not None


def test_health_query_parameter_binding_and_result(disposable_database):
    with Database(disposable_database) as db:
        assert db.health_check() is True
        db.execute(
            "CREATE TABLE public.api_test_items (id integer PRIMARY KEY, value text NOT NULL)"
        )
        db.execute(
            "INSERT INTO public.api_test_items (id, value) VALUES (:id, :value)",
            {"id": 1, "value": "initial"},
        )
        malicious = "x'; DROP TABLE public.api_test_items; --"
        db.execute(
            "INSERT INTO public.api_test_items (id, value) VALUES (:id, :value)",
            {"id": 2, "value": malicious},
        )
        result = db.query(
            "SELECT id, value FROM public.api_test_items WHERE id = :id",
            {"id": 2},
        )
        assert result.columns == ("id", "value")
        assert len(result) == 1
        assert result.first() == {"id": 2, "value": malicious}
        assert result.scalar() == 2
        assert result.to_dicts() == [{"id": 2, "value": malicious}]
        rows = db.query("SELECT id, value FROM public.api_test_items ORDER BY id").to_dicts()
        assert rows == [{"id": 1, "value": "initial"}, {"id": 2, "value": malicious}]


def test_read_only_api_rejects_writes(disposable_database):
    with Database(disposable_database) as db:
        db.execute("CREATE TABLE public.readonly_test (id integer PRIMARY KEY)")
        with pytest.raises(ReadOnlyQueryError):
            db.query("INSERT INTO public.readonly_test (id) VALUES (1)")
        with pytest.raises(ReadOnlyQueryError):
            db.query("UPDATE public.readonly_test SET id = 2")
        with pytest.raises(ReadOnlyQueryError):
            validate_read_sql("SELECT 1; SELECT 2")
        with pytest.raises(ReadOnlyQueryError):
            validate_read_sql("SELECT * FROM public.readonly_test FOR UPDATE")
        with pytest.raises(ReadOnlyQueryError):
            db.query("SELECT * FROM public.readonly_test INTO new_table")
        with db.connection() as connection:
            with pytest.raises(ReadOnlyQueryError):
                execute_read(connection, "DELETE FROM public.readonly_test")


def test_transaction_commit_rollback_and_session_scopes(disposable_database):
    with Database(disposable_database) as db:
        db.execute("CREATE TABLE public.tx_test (id integer PRIMARY KEY, value text)")

        with db.transaction() as connection:
            execute_write(
                connection,
                "INSERT INTO public.tx_test (id, value) VALUES (:id, :value)",
                {"id": 1, "value": "committed"},
            )
        assert db.query("SELECT value FROM public.tx_test WHERE id = 1").scalar() == "committed"

        with pytest.raises(RuntimeError):
            with db.transaction() as connection:
                execute_write(
                    connection,
                    "INSERT INTO public.tx_test (id, value) VALUES (:id, :value)",
                    {"id": 2, "value": "rolled-back"},
                )
                raise RuntimeError("force rollback")
        assert db.query("SELECT count(*) FROM public.tx_test").scalar() == 1

        with db.session() as session:
            session.execute(
                text("INSERT INTO public.tx_test (id, value) VALUES (:id, :value)"),
                {"id": 3, "value": "session-commit"},
            )
        assert (
            db.query("SELECT value FROM public.tx_test WHERE id = 3").scalar() == "session-commit"
        )

        with pytest.raises(RuntimeError):
            with db.session() as session:
                session.execute(
                    text("INSERT INTO public.tx_test (id, value) VALUES (:id, :value)"),
                    {"id": 4, "value": "session-rollback"},
                )
                raise RuntimeError("force rollback")
        assert db.query("SELECT count(*) FROM public.tx_test WHERE id = 4").scalar() == 0


def test_query_errors_and_inspect(disposable_database):
    with Database(disposable_database) as db:
        db.execute("CREATE TABLE public.inspect_test (id integer PRIMARY KEY)")
        info = db.inspect()
        assert info["database"] == disposable_database.database
        assert info["user"] == disposable_database.user
        assert info["server_version"]
        assert "public" in info["schemas"]
        assert "inspect_test" in info["tables"]["public"]
        with pytest.raises(DatabaseQueryError) as error:
            db.query("SELECT * FROM public.definitely_missing_table")
        assert error.value.sqlstate == "42P01"
        with pytest.raises(DatabaseQueryError):
            db.query("SELECT :value AS v", ["not", "a", "mapping"])


def test_connection_failure_is_sanitized():
    config = PostgresConfig(
        environment="dev",
        host="127.0.0.1",
        port=1,
        user="nooshare",
        password="super-secret-password-value",
        database="nooshare_dev",
        connect_timeout=1,
    )
    with Database(config) as db:
        with pytest.raises(DatabaseConnectionError) as error:
            db.health_check()
        assert "super-secret-password-value" not in str(error.value)


def test_engine_lifecycle_and_resource_release(disposable_database):
    checkouts = 0
    checkins = 0

    db = Database(disposable_database)
    event.listen(db.engine, "checkout", lambda *args: None)
    event.listen(db.engine, "checkin", lambda *args: None)

    def on_checkout(*args):
        nonlocal checkouts
        checkouts += 1

    def on_checkin(*args):
        nonlocal checkins
        checkins += 1

    event.listen(db.engine, "checkout", on_checkout)
    event.listen(db.engine, "checkin", on_checkin)
    db.health_check()
    assert checkouts > 0
    assert checkins == checkouts
    assert db.engine.pool.checkedout() == 0
    db.dispose()
    assert db.engine.pool.checkedout() == 0
    with pytest.raises(DatabaseError):
        db.query("SELECT 1")


def test_database_context_disposes_engine(disposable_database):
    with Database(disposable_database) as db:
        assert db.health_check() is True
    assert db.engine.pool.checkedout() == 0
    with pytest.raises(DatabaseError):
        db.query("SELECT 1")
