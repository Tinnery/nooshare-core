"""Runnable example for the generic PostgreSQL access API.

Uses only a temporary table created inside a transaction that drops on commit,
so it does not modify persistent business objects.
"""

from __future__ import annotations

from nooshare_core.config import load_settings
from nooshare_core.warehouse.database import Database, execute_read, execute_write


def main() -> int:
    settings = load_settings()
    with Database(settings.postgres) as db:
        if not db.health_check():
            raise SystemExit("database health check failed")
        info = db.inspect()
        print(f"connected: database={info['database']} schemas={len(info['schemas'])}")

        with db.transaction() as connection:
            execute_write(
                connection,
                "CREATE TEMP TABLE example_items ("
                "id integer PRIMARY KEY, value text NOT NULL"
                ") ON COMMIT DROP",
            )
            execute_write(
                connection,
                "INSERT INTO example_items (id, value) VALUES (:id, :value)",
                {"id": 1, "value": "parameterised"},
            )
            result = execute_read(
                connection,
                "SELECT id, value FROM example_items WHERE id = :id",
                {"id": 1},
            )
            print(result.to_dicts())

        # Read-only query helper on a fresh READ ONLY transaction.
        print(db.query("SELECT :value AS value", {"value": "ok"}).to_dicts())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
