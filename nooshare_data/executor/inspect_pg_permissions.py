"""Read-only inventory of effective PostgreSQL privileges for the configured login.

This command intentionally accepts no SQL or database object names from its caller.
It only reads PostgreSQL catalogs and emits metadata; it never reads application rows.
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from typing import Any

import psycopg
from psycopg.rows import dict_row


IDENTITY_SQL = """
SELECT
    current_database() AS database,
    current_user AS current_user,
    session_user AS session_user,
    current_setting('server_version') AS server_version,
    current_setting('transaction_read_only') AS transaction_read_only,
    current_setting('row_security') AS row_security
"""

DATABASE_PRIVILEGES_SQL = """
SELECT
    has_database_privilege(current_database(), 'CONNECT') AS connect,
    has_database_privilege(current_database(), 'CREATE') AS "create",
    has_database_privilege(current_database(), 'TEMP') AS temporary
"""

ROLE_SQL = """
SELECT
    rolname AS role,
    rolsuper AS superuser,
    rolinherit AS inherit,
    rolcreaterole AS create_role,
    rolcreatedb AS create_database,
    rolcanlogin AS can_login,
    rolreplication AS replication,
    rolbypassrls AS bypass_row_security
FROM pg_roles
WHERE rolname = current_user
"""

MEMBERSHIPS_SQL = """
SELECT
    granted.rolname AS granted_role,
    membership.admin_option,
    membership.inherit_option,
    membership.set_option
FROM pg_auth_members AS membership
JOIN pg_roles AS granted ON granted.oid = membership.roleid
JOIN pg_roles AS member ON member.oid = membership.member
WHERE member.rolname = current_user
ORDER BY granted.rolname
"""

SCHEMAS_SQL = """
SELECT
    namespace.nspname AS schema,
    pg_get_userbyid(namespace.nspowner) AS owner,
    has_schema_privilege(namespace.oid, 'USAGE') AS usage,
    has_schema_privilege(namespace.oid, 'CREATE') AS "create"
FROM pg_namespace AS namespace
WHERE namespace.nspname <> 'information_schema'
  AND namespace.nspname NOT LIKE 'pg_%'
ORDER BY namespace.nspname
"""

RELATIONS_SQL = """
SELECT
    namespace.nspname AS schema,
    relation.relname AS name,
    CASE relation.relkind
        WHEN 'r' THEN 'table'
        WHEN 'p' THEN 'partitioned_table'
        WHEN 'v' THEN 'view'
        WHEN 'm' THEN 'materialized_view'
        WHEN 'f' THEN 'foreign_table'
        WHEN 'S' THEN 'sequence'
    END AS kind,
    pg_get_userbyid(relation.relowner) AS owner,
    CASE WHEN relation.relkind <> 'S'
        THEN has_table_privilege(relation.oid, 'SELECT') END AS "select",
    CASE WHEN relation.relkind <> 'S'
        THEN has_table_privilege(relation.oid, 'INSERT') END AS "insert",
    CASE WHEN relation.relkind <> 'S'
        THEN has_table_privilege(relation.oid, 'UPDATE') END AS "update",
    CASE WHEN relation.relkind <> 'S'
        THEN has_table_privilege(relation.oid, 'DELETE') END AS "delete",
    CASE WHEN relation.relkind = 'S'
        THEN has_sequence_privilege(relation.oid, 'USAGE') END AS sequence_usage,
    CASE WHEN relation.relkind = 'S'
        THEN has_sequence_privilege(relation.oid, 'SELECT') END AS sequence_select,
    CASE WHEN relation.relkind = 'S'
        THEN has_sequence_privilege(relation.oid, 'UPDATE') END AS sequence_update,
    relation.relrowsecurity AS row_security_enabled,
    relation.relforcerowsecurity AS row_security_forced,
    (
        SELECT count(*)
        FROM pg_policy AS policy
        WHERE policy.polrelid = relation.oid
    ) AS row_security_policy_count
FROM pg_class AS relation
JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
WHERE namespace.nspname <> 'information_schema'
  AND namespace.nspname NOT LIKE 'pg_%'
  AND relation.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
ORDER BY namespace.nspname, relation.relname
"""

COLUMN_PRIVILEGES_SQL = """
SELECT
    namespace.nspname AS schema,
    relation.relname AS relation,
    attribute.attname AS column,
    has_column_privilege(attribute.attrelid, attribute.attnum, 'SELECT') AS "select",
    has_column_privilege(attribute.attrelid, attribute.attnum, 'INSERT') AS "insert",
    has_column_privilege(attribute.attrelid, attribute.attnum, 'UPDATE') AS "update",
    has_column_privilege(attribute.attrelid, attribute.attnum, 'REFERENCES') AS "references"
FROM pg_attribute AS attribute
JOIN pg_class AS relation ON relation.oid = attribute.attrelid
JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
WHERE namespace.nspname <> 'information_schema'
  AND namespace.nspname NOT LIKE 'pg_%'
  AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND attribute.attnum > 0
  AND NOT attribute.attisdropped
  AND (
      has_column_privilege(attribute.attrelid, attribute.attnum, 'SELECT')
      OR has_column_privilege(attribute.attrelid, attribute.attnum, 'INSERT')
      OR has_column_privilege(attribute.attrelid, attribute.attnum, 'UPDATE')
      OR has_column_privilege(attribute.attrelid, attribute.attnum, 'REFERENCES')
  )
ORDER BY namespace.nspname, relation.relname, attribute.attnum
"""

EXPECTED_DATABASE = os.getenv("EXPECTED_PG_DATABASE", "nooshare")
EXPECTED_USER = os.getenv("EXPECTED_PG_USER", "nooshare")


def validate_identity(identity: dict[str, Any]) -> None:
    """Fail closed unless both the login and active role match the intended identity."""
    if identity.get("database") != EXPECTED_DATABASE:
        raise ValueError("UNEXPECTED_DATABASE")
    if identity.get("current_user") != EXPECTED_USER:
        raise ValueError("UNEXPECTED_CURRENT_USER")
    if identity.get("session_user") != EXPECTED_USER:
        raise ValueError("UNEXPECTED_SESSION_USER")
    if identity.get("transaction_read_only") != "on":
        raise ValueError("INSPECTION_TRANSACTION_NOT_READ_ONLY")


def fetch_all(connection: psycopg.Connection, query: str) -> list[dict[str, Any]]:
    return [dict(row) for row in connection.execute(query).fetchall()]


def build_report(connection: psycopg.Connection) -> dict[str, Any]:
    identity = dict(connection.execute(IDENTITY_SQL).fetchone())
    validate_identity(identity)

    database_privileges = dict(connection.execute(DATABASE_PRIVILEGES_SQL).fetchone())
    role = connection.execute(ROLE_SQL).fetchone()
    if role is None:
        raise ValueError("CURRENT_ROLE_NOT_FOUND")

    schemas = fetch_all(connection, SCHEMAS_SQL)
    relations = fetch_all(connection, RELATIONS_SQL)
    column_privileges = fetch_all(connection, COLUMN_PRIVILEGES_SQL)
    memberships = fetch_all(connection, MEMBERSHIPS_SQL)

    relation_kinds = Counter(item["kind"] for item in relations)
    relation_write_access = sum(
        bool(item["insert"] or item["update"] or item["delete"])
        for item in relations
        if item["kind"] != "sequence"
    )

    return {
        "identity": identity,
        "database_privileges": database_privileges,
        "role": dict(role),
        "role_memberships": memberships,
        "schemas": schemas,
        "relations": relations,
        "column_privileges": column_privileges,
        "summary": {
            "schema_count": len(schemas),
            "relation_count": len(relations),
            "relation_kinds": dict(sorted(relation_kinds.items())),
            "relations_with_any_table_level_dml": relation_write_access,
            "relations_with_full_table_level_dml": sum(
                all(bool(item[key]) for key in ("select", "insert", "update", "delete"))
                for item in relations
                if item["kind"] != "sequence"
            ),
            "columns_with_effective_privileges": len(column_privileges),
            "sequences_with_usage": sum(
                bool(item["sequence_usage"])
                for item in relations
                if item["kind"] == "sequence"
            ),
        },
    }


def postgres_connection_args() -> dict[str, Any]:
    """Build an explicit password-authenticated connection using the Actions secret."""
    password = os.getenv("PRO_PG_PASSWORD", "")
    if not password:
        raise ValueError("PRO_PG_PASSWORD_MISSING")
    return {
        "host": os.getenv("PGHOST", "127.0.0.1"),
        "port": int(os.getenv("PGPORT", "15432")),
        "user": os.getenv("PGUSER", EXPECTED_USER),
        "dbname": os.getenv("PGDATABASE", EXPECTED_DATABASE),
        "password": password,
        "passfile": "/dev/null",
        "connect_timeout": 10,
        "application_name": "nooshare-data-permission-inspector",
        "options": (
            "-c default_transaction_read_only=on "
            "-c statement_timeout=15000 "
            "-c lock_timeout=5000"
        ),
        "row_factory": dict_row,
    }


def main() -> int:
    try:
        connection_args = postgres_connection_args()
        with psycopg.connect(**connection_args) as connection:
            connection.execute("SET TRANSACTION READ ONLY")
            report = build_report(connection)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str))
        return 0
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    except psycopg.OperationalError as error:
        cause = error.__cause__ or error.__context__
        cause_type = type(cause).__name__ if cause is not None else "NONE"
        os_error = getattr(cause, "errno", None)
        code = error.sqlstate or "UNKNOWN"
        print(
            f"POSTGRES_CONNECT_FAILED class={type(error).__name__} "
            f"cause={cause_type} errno={os_error} SQLSTATE={code}",
            file=sys.stderr,
        )
        return 1
    except psycopg.Error as error:
        code = error.sqlstate or "UNKNOWN"
        print(
            f"POSTGRES_INSPECTION_FAILED class={type(error).__name__} SQLSTATE={code}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
