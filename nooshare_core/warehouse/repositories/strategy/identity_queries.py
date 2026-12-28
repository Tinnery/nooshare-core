"""Low-level read-only PostgreSQL queries for StrategyRun identity verification."""

from __future__ import annotations

from typing import Any

import psycopg

RUN_COLUMNS = (
    "strategy_run_id, experiment_id, variant_id, plugin_id, plugin_version, "
    "strategy_repo_commit_hash, plugin_artifact_sha256, contract_version, "
    "identity_verification, params, param_schema_version, universe, "
    "universe_dataset_id, input_fingerprints, signal_dataset_schema_version, "
    "signal_dataset_content_hash, signal_dataset_row_count, status, result_summary"
)


class IdentityQueryError(RuntimeError):
    """An identity verification query could not be executed."""


def read_strategy_run_row(
    db_url: str, strategy_run_id: str
) -> dict[str, Any] | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        row = conn.execute(
            f"SELECT {RUN_COLUMNS} FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
            (strategy_run_id,),
        ).fetchone()
    if row is None:
        return None
    keys = [name.strip() for name in RUN_COLUMNS.split(",")]
    return dict(zip(keys, row))


def read_variant_row(db_url: str, variant_id: str) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        return conn.execute(
            "SELECT experiment_id, plugin_id, plugin_version, param_schema_version, "
            "params, params_sha256 FROM strategy_lab.experiment_variant_definition "
            "WHERE variant_id = %s",
            (variant_id,),
        ).fetchone()


def read_universe_dataset_row(
    db_url: str, dataset_id: str
) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        return conn.execute(
            "SELECT membership_content_hash, definition_id, definition_version, temporal_semantics "
            "FROM strategy_lab.universe_dataset WHERE universe_dataset_id = %s",
            (dataset_id,),
        ).fetchone()


def count_signal_dataset_rows(db_url: str, strategy_run_id: str) -> int:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        return int(
            conn.execute(
                "SELECT count(*) FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s",
                (strategy_run_id,),
            ).fetchone()[0]
        )


def read_path_config_rows(
    db_url: str, strategy_run_id: str
) -> tuple[list[tuple], list[tuple]]:
    try:
        with psycopg.connect(db_url) as conn:
            conn.read_only = True
            eval_rows = conn.execute(
                "SELECT price_convention, reference_basis, horizons, universe_tag "
                "FROM backtest.signal_evaluation_run WHERE strategy_run_id = %s",
                (strategy_run_id,),
            ).fetchall()
            backtest_rows = conn.execute(
                "SELECT b.backtest_run_id, b.initial_cash, m.execution_semantics "
                "FROM backtest.backtest_run b "
                "LEFT JOIN backtest.run_manifest m USING (backtest_run_id) "
                "WHERE b.strategy_run_id = %s",
                (strategy_run_id,),
            ).fetchall()
    except psycopg.Error as exc:
        raise IdentityQueryError(str(exc)) from exc
    return eval_rows, backtest_rows


def count_evaluation_path_rows(
    db_url: str, *, path: str, strategy_run_id: str
) -> int:
    table = {
        "signal_evaluation": "backtest.signal_evaluation_run",
        "portfolio_backtest": "backtest.backtest_run",
    }[path]
    try:
        with psycopg.connect(db_url) as conn:
            conn.read_only = True
            return int(
                conn.execute(
                    f"SELECT count(*) FROM {table} WHERE strategy_run_id = %s",
                    (strategy_run_id,),
                ).fetchone()[0]
            )
    except psycopg.Error as exc:
        raise IdentityQueryError(str(exc)) from exc


__all__ = [
    "IdentityQueryError",
    "count_evaluation_path_rows",
    "count_signal_dataset_rows",
    "read_path_config_rows",
    "read_strategy_run_row",
    "read_universe_dataset_row",
    "read_variant_row",
]
