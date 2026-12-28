"""Read-only PostgreSQL queries backing the Strategy Provider API."""

from __future__ import annotations

from typing import Any

from nooshare_core.warehouse.database.legacy_strategy import get_connection

RUN_COLUMNS = (
    "strategy_run_id",
    "experiment_id",
    "variant_id",
    "plugin_id",
    "plugin_version",
    "strategy_repo_commit_hash",
    "plugin_artifact_sha256",
    "contract_version",
    "identity_verification",
    "params",
    "param_schema_version",
    "random_seed",
    "universe",
    "universe_dataset_id",
    "decision_cadence",
    "resolution",
    "price_convention",
    "backtest_runtime_version",
    "input_fingerprints",
    "signal_dataset_schema_version",
    "signal_dataset_content_hash",
    "signal_dataset_row_count",
    "signal_dataset_ordering",
    "status",
    "failure_reason",
    "result_summary",
    "started_at",
    "finished_at",
)

SIGNAL_COLUMNS = (
    "signal_id",
    "listing_id",
    "signal_date",
    "signal_type",
    "score",
    "reason",
    "schema_version",
    "ordinal",
)


def _fetch(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def provider_health_count() -> int:
    rows = _fetch("SELECT count(*) AS n FROM strategy_lab.strategy_run")
    return int(rows[0]["n"])


def list_strategy_runs(
    *,
    limit: int,
    offset: int,
    experiment_id: str | None = None,
    variant_id: str | None = None,
    plugin_id: str | None = None,
    identity_verification: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("experiment_id", experiment_id),
        ("variant_id", variant_id),
        ("plugin_id", plugin_id),
        ("identity_verification", identity_verification),
        ("status", status),
    ):
        if value is not None:
            where.append(f"{column} = %s")
            params.append(value)
    clause = f"WHERE {' AND '.join(where)} " if where else ""
    return _fetch(
        f"SELECT {', '.join(RUN_COLUMNS)} FROM strategy_lab.strategy_run {clause}"
        "ORDER BY started_at DESC, strategy_run_id LIMIT %s OFFSET %s",
        (*params, limit, offset),
    )


def get_strategy_run(strategy_run_id: str) -> list[dict[str, Any]]:
    return _fetch(
        f"SELECT {', '.join(RUN_COLUMNS)} FROM strategy_lab.strategy_run "
        "WHERE strategy_run_id = %s",
        (strategy_run_id,),
    )


def get_signal_dataset_head(strategy_run_id: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT signal_dataset_schema_version, signal_dataset_content_hash, "
        "signal_dataset_row_count, signal_dataset_ordering "
        "FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
        (strategy_run_id,),
    )


def list_signal_dataset_rows(
    strategy_run_id: str,
    *,
    limit: int,
    offset: int,
    listing_id: str | None = None,
    signal_type: str | None = None,
) -> list[dict[str, Any]]:
    where = ["strategy_run_id = %s"]
    params: list[Any] = [strategy_run_id]
    if listing_id is not None:
        where.append("listing_id = %s")
        params.append(listing_id)
    if signal_type is not None:
        where.append("signal_type = %s")
        params.append(signal_type)
    return _fetch(
        f"SELECT {', '.join(SIGNAL_COLUMNS)} FROM strategy_lab.signal_dataset "
        f"WHERE {' AND '.join(where)} ORDER BY ordinal LIMIT %s OFFSET %s",
        (*params, limit, offset),
    )


def get_selection_dataset_head(strategy_run_id: str) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT signal_dataset_schema_version, signal_dataset_content_hash, "
        "signal_dataset_row_count FROM strategy_lab.strategy_run "
        "WHERE strategy_run_id = %s",
        (strategy_run_id,),
    )


def count_selection_days(strategy_run_id: str) -> int:
    rows = _fetch(
        "SELECT count(*) AS decision_day_count FROM strategy_lab.signal_selection_day "
        "WHERE strategy_run_id = %s",
        (strategy_run_id,),
    )
    return int(rows[0]["decision_day_count"])


def count_selection_rows(strategy_run_id: str) -> int:
    rows = _fetch(
        "SELECT count(*) AS selection_row_count FROM strategy_lab.signal_selection "
        "WHERE strategy_run_id = %s",
        (strategy_run_id,),
    )
    return int(rows[0]["selection_row_count"])


def list_selection_days(
    strategy_run_id: str, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    return _fetch(
        "SELECT signal_date, selection_count "
        "FROM strategy_lab.signal_selection_day "
        "WHERE strategy_run_id = %s "
        "ORDER BY signal_date LIMIT %s OFFSET %s",
        (strategy_run_id, limit, offset),
    )


def list_selection_rows(
    strategy_run_id: str, dates: list
) -> list[dict[str, Any]]:
    if not dates:
        return []
    return _fetch(
        "SELECT signal_date, listing_id, rank, score "
        "FROM strategy_lab.signal_selection "
        "WHERE strategy_run_id = %s AND signal_date = ANY(%s) "
        "ORDER BY signal_date, rank",
        (strategy_run_id, dates),
    )


def list_experiment_definitions(
    *, limit: int, offset: int
) -> list[dict[str, Any]]:
    return _fetch(
        """
        SELECT experiment_id, experiment_key, name, description,
               research_question, hypothesis, comparison_dimensions,
               research_scope, definition_version, created_source, created_at
        FROM strategy_lab.experiment_definition
        ORDER BY created_at DESC, experiment_id
        LIMIT %s OFFSET %s
        """,
        (limit, offset),
    )


def count_experiment_definitions() -> int:
    rows = _fetch("SELECT count(*) AS total FROM strategy_lab.experiment_definition")
    return int(rows[0]["total"])


def get_experiment_definitions(experiment_id: str) -> list[dict[str, Any]]:
    return _fetch(
        """
        SELECT experiment_id, experiment_key, name, description,
               research_question, hypothesis, comparison_dimensions,
               research_scope, definition_version, created_source, created_at
        FROM strategy_lab.experiment_definition
        WHERE experiment_id = %s
        """,
        (experiment_id,),
    )


def list_experiment_variants(experiment_id: str) -> list[dict[str, Any]]:
    return _fetch(
        """
        SELECT variant_id, experiment_id, variant_key, name, plugin_id,
               plugin_version, param_schema_version, params, params_sha256,
               change_description, created_at
        FROM strategy_lab.experiment_variant_definition
        WHERE experiment_id = %s
        ORDER BY created_at, variant_id
        """,
        (experiment_id,),
    )
