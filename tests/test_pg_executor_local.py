import os
from uuid import uuid4

import psycopg
import pytest

from nooshare_core.warehouse.executor.request_execution import execute_request, validate_request
from nooshare_core.warehouse.executor.sql_policy import validate_sql

pytestmark = pytest.mark.integration_local

if os.getenv("NOOSHARE_RUN_LOCAL_DB_TESTS") != "1":
    pytest.skip(
        "set NOOSHARE_RUN_LOCAL_DB_TESTS=1 with an isolated PostgreSQL server",
        allow_module_level=True,
    )


def connection_config():
    return {
        "host": os.getenv("PGHOST", "127.0.0.1"),
        "port": int(os.getenv("PGPORT", "5432")),
        "user": os.getenv("PGUSER", "nooshare"),
        "password": os.getenv("PGPASSWORD") or None,
        "dbname": os.getenv("PGDATABASE", "nooshare_dev"),
    }


def execute(mode, sql_text, *, commit=False):
    request = validate_request(
        {
            "schema_version": "nooshare-core.pg-execute.request.v1",
            "request_id": str(uuid4()),
            "mode": mode,
            "sql": sql_text,
            "commit": commit,
            "commit_confirmation": "COMMIT" if commit else "",
        }
    )
    statement = validate_sql(sql_text, mode)
    return execute_request(connection_config(), request, statement["statement_type"])


def test_local_postgres_read_and_dml_transactions():
    table_name = "nooshare_executor_test"
    config = connection_config()
    with psycopg.connect(**config) as conn:
        identity = conn.execute("SELECT current_database(), current_user").fetchone()
        assert identity == ("nooshare_dev", "nooshare")
        conn.execute(f"DROP TABLE IF EXISTS public.{table_name}")
        conn.execute(
            f"CREATE TABLE public.{table_name} (id integer PRIMARY KEY, value text NOT NULL)"
        )
        conn.execute(f"INSERT INTO public.{table_name} (id, value) VALUES (1, 'initial')")
        conn.commit()

    try:
        read_result = execute(
            "read",
            f"SELECT id, value FROM public.{table_name} WHERE id = 1",
        )
        assert read_result["rows"] == [{"id": 1, "value": "initial"}]
        assert read_result["identity"]["database"] == "nooshare_dev"
        assert read_result["identity"]["current_user"] == "nooshare"
        assert read_result["identity"]["superuser"] is False

        preview = execute(
            "write",
            f"UPDATE public.{table_name} SET value = 'preview' WHERE id = 1 RETURNING value",
        )
        assert preview["rolled_back"] is True
        assert preview["committed"] is False
        assert preview["affected_rows"] == 1
        assert preview["rows"] == [{"value": "preview"}]

        with psycopg.connect(**config) as conn:
            assert (
                conn.execute(f"SELECT value FROM public.{table_name} WHERE id = 1").fetchone()[0]
                == "initial"
            )

        inserted = execute(
            "write",
            f"INSERT INTO public.{table_name} (id, value) VALUES (2, 'inserted') RETURNING id",
            commit=True,
        )
        assert inserted["committed"] is True
        assert inserted["affected_rows"] == 1

        updated = execute(
            "write",
            f"UPDATE public.{table_name} SET value = 'committed' WHERE id = 1 RETURNING value",
            commit=True,
        )
        assert updated["rows"] == [{"value": "committed"}]

        deleted = execute(
            "write",
            f"DELETE FROM public.{table_name} WHERE id = 2 RETURNING id",
            commit=True,
        )
        assert deleted["rows"] == [{"id": 2}]
    finally:
        with psycopg.connect(**config) as conn:
            conn.execute(f"DROP TABLE IF EXISTS public.{table_name}")
            conn.commit()
