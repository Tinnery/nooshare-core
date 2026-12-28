"""Low-level PostgreSQL access to immutable Experiment / Variant definition rows."""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.types.json import Jsonb

_EXPERIMENT_COLUMNS = (
    "experiment_id, experiment_key, name, description, research_question, "
    "hypothesis, comparison_dimensions, research_scope, definition_version, "
    "created_source, created_at"
)
_VARIANT_COLUMNS = (
    "variant_id, experiment_id, variant_key, name, plugin_id, plugin_version, "
    "param_schema_version, params, params_sha256, change_description, created_at"
)


def _row_dict(cursor, row) -> dict[str, Any]:
    names = [d[0] for d in cursor.description]
    return dict(zip(names, row, strict=True))


def insert_experiment_row(
    db_url: str,
    *,
    experiment_id: str,
    experiment_key: str,
    name: str,
    description: str | None,
    research_question: str,
    hypothesis: str,
    comparison_dimensions: tuple[str, ...],
    research_scope: dict[str, Any],
    definition_version: str,
    created_source: str,
) -> dict[str, Any] | None:
    with psycopg.connect(db_url) as conn:
        cur = conn.execute(
            f"""
            INSERT INTO strategy_lab.experiment_definition (
                experiment_id, experiment_key, name, description,
                research_question, hypothesis, comparison_dimensions,
                research_scope, definition_version, created_source
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING {_EXPERIMENT_COLUMNS}
            """,
            (
                experiment_id,
                experiment_key,
                name,
                description,
                research_question,
                hypothesis,
                Jsonb(list(comparison_dimensions)),
                Jsonb(research_scope),
                definition_version,
                created_source,
            ),
        )
        row = cur.fetchone()
        if row is None:
            return None
        result = _row_dict(cur, row)
        conn.commit()
        return result


def list_experiment_rows(
    db_url: str, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        cur = conn.execute(
            f"""
            SELECT {_EXPERIMENT_COLUMNS}
            FROM strategy_lab.experiment_definition
            ORDER BY created_at DESC, experiment_id
            LIMIT %s OFFSET %s
            """,
            (limit, offset),
        )
        return [_row_dict(cur, row) for row in cur.fetchall()]


def get_experiment_row(db_url: str, experiment_id: str) -> dict[str, Any] | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        cur = conn.execute(
            f"SELECT {_EXPERIMENT_COLUMNS} "
            "FROM strategy_lab.experiment_definition WHERE experiment_id = %s",
            (experiment_id,),
        )
        row = cur.fetchone()
        return None if row is None else _row_dict(cur, row)


def insert_experiment_variant_row(
    db_url: str,
    *,
    variant_id: str,
    experiment_id: str,
    variant_key: str,
    name: str,
    plugin_id: str,
    plugin_version: str,
    param_schema_version: str,
    params: dict[str, Any],
    params_sha256: str,
    change_description: str,
) -> tuple[str, dict[str, Any] | None]:
    """Return ('ok'|'missing_parent'|'conflict', row)."""
    with psycopg.connect(db_url) as conn:
        parent = conn.execute(
            "SELECT 1 FROM strategy_lab.experiment_definition WHERE experiment_id = %s",
            (experiment_id,),
        ).fetchone()
        if parent is None:
            return "missing_parent", None
        cur = conn.execute(
            f"""
            INSERT INTO strategy_lab.experiment_variant_definition (
                variant_id, experiment_id, variant_key, name, plugin_id,
                plugin_version, param_schema_version, params, params_sha256,
                change_description
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING {_VARIANT_COLUMNS}
            """,
            (
                variant_id,
                experiment_id,
                variant_key,
                name,
                plugin_id,
                plugin_version,
                param_schema_version,
                Jsonb(params),
                params_sha256,
                change_description,
            ),
        )
        row = cur.fetchone()
        if row is None:
            return "conflict", None
        result = _row_dict(cur, row)
        conn.commit()
        return "ok", result


def get_experiment_variant_row(
    db_url: str, variant_id: str
) -> dict[str, Any] | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        cur = conn.execute(
            f"SELECT {_VARIANT_COLUMNS} "
            "FROM strategy_lab.experiment_variant_definition WHERE variant_id = %s",
            (variant_id,),
        )
        row = cur.fetchone()
        return None if row is None else _row_dict(cur, row)


def list_experiment_variant_rows(
    db_url: str, experiment_id: str
) -> list[dict[str, Any]] | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        parent = conn.execute(
            "SELECT 1 FROM strategy_lab.experiment_definition WHERE experiment_id = %s",
            (experiment_id,),
        ).fetchone()
        if parent is None:
            return None
        cur = conn.execute(
            f"SELECT {_VARIANT_COLUMNS} "
            "FROM strategy_lab.experiment_variant_definition "
            "WHERE experiment_id = %s ORDER BY created_at, variant_id",
            (experiment_id,),
        )
        return [_row_dict(cur, row) for row in cur.fetchall()]


__all__ = [
    "get_experiment_row",
    "get_experiment_variant_row",
    "insert_experiment_row",
    "insert_experiment_variant_row",
    "list_experiment_rows",
    "list_experiment_variant_rows",
]
