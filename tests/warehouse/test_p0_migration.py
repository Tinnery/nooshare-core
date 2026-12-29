"""Fresh-install + downgrade contract for Warehouse-authorized PostgreSQL schemas.

Runs only against a uniquely named disposable database. It proves:
- the Alembic graph creates exactly the current Warehouse-owned ORM tables;
- the database identity is the throwaway CI PostgreSQL 16 database (not DEV);
- Alembic's independent ledger remains pinned to public through upgrade/downgrade;
- downgrading to the end of the Market baseline removes only later domain objects.

Never point this test at either long-lived database (nooshare_dev / nooshare).
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from nooshare_core.warehouse.schema import Base

REPO_ROOT = Path(__file__).resolve().parents[2]

# These migration lifecycle tests require the disposable PostgreSQL service.
# The standard CI checks job has no database; only the dedicated integration
# job sets NOOSHARE_RUN_LOCAL_DB_TESTS=1 and WAREHOUSE_TEST_PG_* explicitly.
pytestmark = [
    pytest.mark.integration_local,
    pytest.mark.skipif(
        os.getenv("NOOSHARE_RUN_LOCAL_DB_TESTS") != "1",
        reason="requires the isolated PostgreSQL integration job",
    ),
]
AUTHORIZED_SCHEMAS = ("market", "strategy_lab", "backtest", "tong", "ju")
P0_TABLES = {
    "strategy_lab.strategy_run",
    "strategy_lab.signal_dataset",
    "backtest.backtest_run",
    "backtest.run_manifest",
}
MARKET_REVISION = "0002_daily_bar_hfq"
HEAD_REVISION = "0021_core_shape_parity"


def _admin_url(dbname: str) -> str:
    """Build a connection string only for the explicit local CI test service."""
    if os.getenv("NOOSHARE_RUN_LOCAL_DB_TESTS") != "1":
        raise RuntimeError("Migration lifecycle tests require NOOSHARE_RUN_LOCAL_DB_TESTS=1")

    host = os.getenv("WAREHOUSE_TEST_PG_HOST", "")
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise RuntimeError("Migration lifecycle tests require an explicitly configured localhost PostgreSQL service")
    port = os.getenv("WAREHOUSE_TEST_PG_PORT", "")
    user = os.getenv("WAREHOUSE_TEST_PG_USER", "")
    password = os.getenv("WAREHOUSE_TEST_PG_PASSWORD", "")
    if not port or not user or not password:
        raise RuntimeError("WAREHOUSE_TEST_PG_PORT/USER/PASSWORD must be explicitly configured")

    if dbname != "postgres" and not dbname.startswith("nooshare_test_core_"):
        raise ValueError("Migration lifecycle tests may connect only to postgres admin DB or nooshare_test_core_* targets")

    return make_conninfo(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
    )


def _expected_tables() -> set[str]:
    return {
        table.fullname
        for table in Base.metadata.tables.values()
        if table.schema in AUTHORIZED_SCHEMAS
    }


def _expected_columns() -> dict[str, set[str]]:
    return {
        table.fullname: {column.name for column in table.columns}
        for table in Base.metadata.tables.values()
        if table.schema in AUTHORIZED_SCHEMAS
    }


def _tables(conn) -> set[str]:
    rows = conn.execute(
        """
        SELECT table_schema || '.' || table_name
        FROM information_schema.tables
        WHERE table_schema = ANY(%s) AND table_type = 'BASE TABLE'
        """,
        (list(AUTHORIZED_SCHEMAS),),
    ).fetchall()
    return {row[0] for row in rows}


def _columns(conn) -> dict[str, set[str]]:
    rows = conn.execute(
        """
        SELECT table_schema || '.' || table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = ANY(%s)
        ORDER BY table_schema, table_name, ordinal_position
        """,
        (list(AUTHORIZED_SCHEMAS),),
    ).fetchall()
    result: dict[str, set[str]] = {}
    for table_name, column_name in rows:
        result.setdefault(table_name, set()).add(column_name)
    return result


def _alembic(dbname: str, *args: str) -> None:
    env = {
        **os.environ,
        "NOOSHARE_ENV": "test",
        "NOOSHARE_TEST_DATABASE": dbname,
        "PGHOST": os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1"),
        "PGPORT": os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432"),
        "PGUSER": os.environ.get("WAREHOUSE_TEST_PG_USER", "nooshare"),
        "PGPASSWORD": os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", ""),
    }
    # This subprocess explicitly selects the disposable test DB; discard any
    # inherited legacy target selector rather than allowing ambiguity.
    env.pop("PGDATABASE", None)
    for key in tuple(env):
        if key.startswith("warehouse_pg_"):
            env.pop(key)
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def _identity(conn) -> tuple[str, int, str]:
    return conn.execute(
        """
        SELECT current_database(),
               current_setting('server_version_num')::integer,
               current_setting('server_version')
        """
    ).fetchone()


def test_p0_migration_upgrade_downgrade() -> None:
    disp = f"nooshare_test_core_warehouse_mig_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    try:
        # The test creates a new database with a random identity and never
        # reuses a shared database name or connection target.
        admin.execute(f'CREATE DATABASE "{disp}"')
        _alembic(disp, "upgrade", "head")

        with psycopg.connect(_admin_url(disp)) as conn:
            database_name, server_version_num, server_version = _identity(conn)
            assert database_name == disp
            assert server_version_num // 10000 >= 16, f"PG {server_version_num // 10000} (expected >= 16)"

            expected_tables = _expected_tables()
            actual_tables = _tables(conn)
            assert actual_tables == expected_tables, (
                f"authorized table mismatch; missing={sorted(expected_tables - actual_tables)}, "
                f"unexpected={sorted(actual_tables - expected_tables)}"
            )
            expected_columns = _expected_columns()
            actual_columns = _columns(conn)
            assert actual_columns == expected_columns, (
                "authorized column mismatch: "
                + "; ".join(
                    f"{table}: missing={sorted(expected_columns.get(table, set()) - actual_columns.get(table, set()))}, "
                    f"unexpected={sorted(actual_columns.get(table, set()) - expected_columns.get(table, set()))}"
                    for table in sorted(set(expected_columns) | set(actual_columns))
                    if expected_columns.get(table, set()) != actual_columns.get(table, set())
                )
            )
            assert P0_TABLES <= actual_tables
            unexpected_schemas = {
                row[0]
                for row in conn.execute(
                    "SELECT schema_name FROM information_schema.schemata "
                    "WHERE schema_name = ANY(%s)",
                    (["iwen", "capital", "cninfo", "indicators"],),
                ).fetchall()
            }
            assert not unexpected_schemas, (
                f"fresh Warehouse migration created out-of-authority schemas: {sorted(unexpected_schemas)}"
            )
            assert len({name for name in actual_tables if name.startswith("market.")}) == 12
            assert len({name for name in actual_tables if name.startswith("tong.")}) == 10
            assert len({name for name in actual_tables if name.startswith("strategy_lab.")}) == 8
            assert len({name for name in actual_tables if name.startswith("backtest.")}) == 15

            assert len({name for name in actual_tables if name.startswith("ju.")}) == 19

            ledger = conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone()
            assert ledger == (HEAD_REVISION,)

            backtest_columns = actual_columns["backtest.backtest_run"]
            assert {"universe_fingerprint", "universe_size"} <= backtest_columns
            listing_nullable = conn.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_schema='backtest' AND table_name='backtest_run'
                  AND column_name='listing_id'
                """
            ).fetchone()
            assert listing_nullable == ("YES",)

        # The downgrade target is the last revision that owns the Market
        # baseline. It must remove quant-research + Tong additions while
        # preserving all 12 current Market tables and the public ledger.
        _alembic(disp, "downgrade", MARKET_REVISION)
        with psycopg.connect(_admin_url(disp)) as conn:
            database_name, server_version_num, server_version = _identity(conn)
            assert database_name == disp
            assert server_version_num // 10000 >= 16, f"PG {server_version_num // 10000} (expected >= 16)"
            remaining = _tables(conn)
            market_tables = {name for name in remaining if name.startswith("market.")}
            assert market_tables == {
                name for name in _expected_tables() if name.startswith("market.")
            }
            assert not (P0_TABLES & remaining)
            assert not any(name.startswith(("tong.", "strategy_lab.", "backtest.")) for name in remaining)
            assert conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone() == (MARKET_REVISION,)
    finally:
        # Connections from the test body are closed before this DROP.
        admin.execute(f'DROP DATABASE IF EXISTS "{disp}"')
        admin.close()



def test_experiment_variant_migration_lifecycle() -> None:
    """0017 install/replay/downgrade is fail-closed and isolated from Legacy."""
    import hashlib
    import importlib.util
    import json

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL

    disp = f"nooshare_test_core_experiment_variant_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    try:
        admin.execute(f'CREATE DATABASE "{disp}"')
        _alembic(disp, "upgrade", "0016_tong_schema")

        with psycopg.connect(_admin_url(disp)) as conn:
            # The old names are deliberately represented by independent legacy
            # tables. 0017 must never inspect, rewrite or drop any of them.
            conn.execute("CREATE TABLE strategy_lab.experiment (sentinel TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE strategy_lab.experiment_variant (sentinel TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE strategy_lab.experiment_run (sentinel TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO strategy_lab.experiment VALUES ('legacy-experiment')")
            conn.execute("INSERT INTO strategy_lab.experiment_variant VALUES ('legacy-variant')")
            conn.execute("INSERT INTO strategy_lab.experiment_run VALUES ('legacy-run')")

        def insert_run(conn, run_id: str, experiment_id, variant_id, *,
                       plugin_id="zscore-topn", plugin_version="1.0.0",
                       params_json='{"alpha":1}', schema_version="1",
                       result_json='{"params_sha256":"' + ("a" * 64) + '"}'):
            conn.execute(
                """
                INSERT INTO strategy_lab.strategy_run (
                    strategy_run_id, experiment_id, variant_id,
                    plugin_id, plugin_version, strategy_repo_commit_hash,
                    plugin_artifact_sha256, contract_version, params,
                    param_schema_version, signal_dataset_schema_version,
                    signal_dataset_content_hash, signal_dataset_row_count,
                    status, result_summary, started_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 'unknown', 'unknown', 'unknown',
                    %s::jsonb, %s, 'p0.v1', %s, 0,
                    'COMPLETED', %s::jsonb, now()
                )
                """,
                (
                    run_id, experiment_id, variant_id, plugin_id, plugin_version,
                    params_json, schema_version, "b" * 64, result_json,
                ),
            )

        # A first install must refuse to guess the meaning of already-populated
        # association columns. These are legacy string values, not mapped IDs.
        with psycopg.connect(_admin_url(disp)) as conn:
            insert_run(conn, "srun-existing-links", "legacy-exp", "legacy-var")
        with pytest.raises(subprocess.CalledProcessError) as first_install_error:
            _alembic(disp, "upgrade", "head")
        assert "first-install refused" in (
            (first_install_error.value.stderr or "") + (first_install_error.value.stdout or "")
        )
        with psycopg.connect(_admin_url(disp)) as conn:
            conn.execute(
                "DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
                ("srun-existing-links",),
            )

        # An incomplete object must not be hidden by CREATE TABLE IF NOT EXISTS.
        with psycopg.connect(_admin_url(disp)) as conn:
            conn.execute(
                "CREATE TABLE strategy_lab.experiment_definition (experiment_id TEXT)"
            )
        with pytest.raises(subprocess.CalledProcessError) as partial_error:
            _alembic(disp, "upgrade", "head")
        assert "installed-state table mismatch" in (
            (partial_error.value.stderr or "") + (partial_error.value.stdout or "")
        )
        with psycopg.connect(_admin_url(disp)) as conn:
            conn.execute("DROP TABLE strategy_lab.experiment_definition")

        _alembic(disp, "upgrade", "head")
        with psycopg.connect(_admin_url(disp)) as conn:
            assert conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone() == (HEAD_REVISION,)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment"
            ).fetchone() == ("legacy-experiment",)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment_variant"
            ).fetchone() == ("legacy-variant",)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment_run"
            ).fetchone() == ("legacy-run",)

            params = {"alpha": 1}
            canonical = json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            params_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            conn.execute(
                """
                INSERT INTO strategy_lab.experiment_definition (
                    experiment_id, experiment_key, name, research_question,
                    hypothesis, comparison_dimensions, research_scope,
                    definition_version, created_source
                ) VALUES ('exp-0017', 'migration-test', 'Migration test',
                          'Does the binding remain immutable?',
                          'A bound run must preserve its definition.',
                          '["plugin","params"]'::jsonb, '{}'::jsonb,
                          '1', 'warehouse-migration-test')
                """
            )
            conn.execute(
                """
                INSERT INTO strategy_lab.experiment_variant_definition (
                    variant_id, experiment_id, variant_key, name, plugin_id,
                    plugin_version, param_schema_version, params, params_sha256,
                    change_description
                ) VALUES (
                    'var-0017', 'exp-0017', 'baseline', 'Baseline',
                    'zscore-topn', '1.0.0', '1', %s::jsonb, %s,
                    'Initial immutable test definition'
                )
                """,
                (canonical, params_hash),
            )

            # The trigger accepts the exact Variant snapshot and rejects any
            # mismatched identity/hash, even when result_summary is NULL/missing.
            insert_run(
                conn, "srun-bound-0017", "exp-0017", "var-0017",
                params_json=canonical, result_json=json.dumps({"params_sha256": params_hash}),
            )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    insert_run(
                        conn, "srun-wrong-plugin", "exp-0017", "var-0017",
                        plugin_id="other-plugin", params_json=canonical,
                        result_json=json.dumps({"params_sha256": params_hash}),
                    )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    insert_run(
                        conn, "srun-missing-hash", "exp-0017", "var-0017",
                        params_json=canonical, result_json="{}",
                    )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    insert_run(
                        conn, "srun-wrong-params", "exp-0017", "var-0017",
                        params_json='{"alpha":2}',
                        result_json=json.dumps({"params_sha256": params_hash}),
                    )

            # Definition rows are immutable at the database boundary.
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.experiment_definition SET name='changed' "
                        "WHERE experiment_id='exp-0017'"
                    )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "DELETE FROM strategy_lab.experiment_variant_definition "
                        "WHERE variant_id='var-0017'"
                    )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.experiment_variant_definition "
                        "SET experiment_id='another-parent' WHERE variant_id='var-0017'"
                    )

            # Bound identity fields are frozen, but unrelated lifecycle updates
            # remain legal; the full run row is not over-frozen.
            conn.execute(
                "UPDATE strategy_lab.strategy_run SET status='COMPLETED' "
                "WHERE strategy_run_id='srun-bound-0017'"
            )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.strategy_run SET plugin_version='2.0.0' "
                        "WHERE strategy_run_id='srun-bound-0017'"
                    )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.strategy_run SET result_summary='{}'::jsonb "
                        "WHERE strategy_run_id='srun-bound-0017'"
                    )

            # An ad-hoc run cannot be attached to a Variant after publication.
            insert_run(conn, "srun-adhoc-0017", None, None)
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.strategy_run SET experiment_id='exp-0017', "
                        "variant_id='var-0017' WHERE strategy_run_id='srun-adhoc-0017'"
                    )

        # Replay the actual 0017 upgrade body after a bound StrategyRun exists.
        # The complete-state validator must take the safe no-op path.
        migration_path = REPO_ROOT / "nooshare_core" / "warehouse" / "migrations" / "warehouse_history" / "versions" / (
            "20261216_0017_experiment_variant_definitions.py"
        )
        spec = importlib.util.spec_from_file_location("warehouse_0017_replay", migration_path)
        assert spec is not None and spec.loader is not None
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        url = URL.create(
            "postgresql+psycopg",
            username=os.environ.get("WAREHOUSE_TEST_PG_USER", "travis"),
            password=os.environ.get("WAREHOUSE_TEST_PG_PASSWORD") or None,
            host=os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1"),
            port=int(os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432")),
            database=disp,
        )
        engine = create_engine(url)
        try:
            with engine.begin() as sa_conn:
                with Operations.context(MigrationContext.configure(sa_conn)):
                    migration.upgrade()
        finally:
            engine.dispose()

        with psycopg.connect(_admin_url(disp)) as conn:
            assert conn.execute(
                "SELECT count(*) FROM strategy_lab.strategy_run "
                "WHERE strategy_run_id='srun-bound-0017'"
            ).fetchone() == (1,)

            # Existing Universe immutability is independent of 0017's new guard.
            dataset_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO strategy_lab.universe_dataset (
                    universe_dataset_id, definition_id, definition_version,
                    definition_sha256, start_date, end_date, temporal_semantics,
                    membership_content_hash, member_interval_count,
                    distinct_listing_count, builder_semantics_version,
                    exclusion_summary, source_fingerprints, strategy_repo_commit_hash
                ) VALUES (%s, 'test', '1', %s, DATE '2024-01-02', DATE '2024-01-02',
                          'valid_time', %s, 1, 1, '1', '{}'::jsonb, '[]'::jsonb, %s)
                """,
                (dataset_id, "c" * 64, "d" * 64, "e" * 40),
            )
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.universe_dataset SET definition_version='2' "
                        "WHERE universe_dataset_id=%s",
                        (dataset_id,),
                    )

            # Remove our StrategyRun rows before downgrade; old association columns
            # must be NULL before a fresh 0017 install is allowed again.
            conn.execute(
                "DELETE FROM strategy_lab.strategy_run "
                "WHERE strategy_run_id IN ('srun-bound-0017', 'srun-adhoc-0017')"
            )

        _alembic(disp, "downgrade", "0016_tong_schema")
        with psycopg.connect(_admin_url(disp)) as conn:
            assert conn.execute(
                "SELECT to_regclass('strategy_lab.experiment_definition')"
            ).fetchone() == (None,)
            assert conn.execute(
                "SELECT to_regprocedure('strategy_lab.reject_universe_mutation()')"
            ).fetchone()[0] is not None
            assert conn.execute(
                "SELECT count(*) FROM pg_trigger t "
                "JOIN pg_class c ON c.oid=t.tgrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='strategy_lab' AND c.relname IN "
                "('universe_dataset','universe_membership') "
                "AND t.tgname='no_silent_overwrite' AND NOT t.tgisinternal"
            ).fetchone() == (2,)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment"
            ).fetchone() == ("legacy-experiment",)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment_variant"
            ).fetchone() == ("legacy-variant",)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment_run"
            ).fetchone() == ("legacy-run",)
            with pytest.raises(psycopg.Error):
                with conn.transaction():
                    conn.execute(
                        "UPDATE strategy_lab.universe_dataset SET definition_version='3' "
                        "WHERE universe_dataset_id=%s",
                        (dataset_id,),
                    )

        _alembic(disp, "upgrade", "head")
        with psycopg.connect(_admin_url(disp)) as conn:
            assert conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone() == (HEAD_REVISION,)
            assert conn.execute(
                "SELECT sentinel FROM strategy_lab.experiment_run"
            ).fetchone() == ("legacy-run",)
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{disp}"')
        admin.close()
"""Patch for tests/test_p0_migration.py — add JU lifecycle and constraint alignment tests."""

# Add this function after the existing helper functions (around line 100)

def _assert_ju_constraint_alignment(conn) -> None:
    """Verify that database constraints match ORM contract for ju.* tables.
    
    For primary key columns, PostgreSQL implicitly enforces NOT NULL.
    This validator checks the final database state (information_schema.columns.is_nullable
    and primary key constraint columns) rather than requiring DDL text to explicitly
    write NOT NULL for PK columns.
    """
    # Get all ju.* tables and their columns
    ju_columns = conn.execute(
        """
        SELECT table_name, column_name, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'ju'
        ORDER BY table_name, ordinal_position
        """
    ).fetchall()
    
    # Get primary key columns for ju.* tables
    ju_pk_columns = conn.execute(
        """
        SELECT kcu.table_name, kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
          AND tc.table_schema = kcu.table_schema
        WHERE tc.table_schema = 'ju'
          AND tc.constraint_type = 'PRIMARY KEY'
        ORDER BY kcu.table_name, kcu.ordinal_position
        """
    ).fetchall()
    
    # Build set of (table, column) that are primary keys
    pk_set = {(row[0], row[1]) for row in ju_pk_columns}
    
    # Build expected constraint state from ORM
    from nooshare_core.warehouse.schema import Base
    expected_pk_columns = {}
    expected_not_null_columns = set()
    
    for table in Base.metadata.tables.values():
        if table.schema != 'ju':
            continue
        table_name = table.name
        # Primary key columns
        for col in table.primary_key.columns:
            expected_pk_columns.setdefault(table_name, set()).add(col.name)
        # Non-PK columns with nullable=False
        for col in table.columns:
            if not col.primary_key and not col.nullable:
                expected_not_null_columns.add((table_name, col.name))
    
    # Verify primary key constraints match
    actual_pk_columns = {}
    for table_name, col_name in pk_set:
        actual_pk_columns.setdefault(table_name, set()).add(col_name)
    
    for table_name in sorted(set(expected_pk_columns) | set(actual_pk_columns)):
        expected = expected_pk_columns.get(table_name, set())
        actual = actual_pk_columns.get(table_name, set())
        assert expected == actual, (
            f"ju.{table_name} primary key mismatch: "
            f"expected={sorted(expected)}, actual={sorted(actual)}"
        )
    
    # Verify NOT NULL constraints for non-PK columns
    # (PK columns are implicitly NOT NULL in PostgreSQL)
    for row in ju_columns:
        table_name, col_name, is_nullable, _ = row
        if (table_name, col_name) in pk_set:
            # PK columns must be NOT NULL (implicitly enforced)
            assert is_nullable == 'NO', (
                f"ju.{table_name}.{col_name} is primary key but is_nullable={is_nullable}"
            )
        elif (table_name, col_name) in expected_not_null_columns:
            # Non-PK columns declared as nullable=False must be NOT NULL
            assert is_nullable == 'NO', (
                f"ju.{table_name}.{col_name} declared nullable=False in ORM "
                f"but is_nullable={is_nullable} in database"
            )


def test_ju_schema_migration_lifecycle() -> None:
    """0019_ju_schema upgrade/downgrade lifecycle and constraint alignment.
    
    Proves:
    - Fresh install creates exactly 19 ju.* tables with correct structure
    - Database constraints (PK, NOT NULL) match ORM contract
    - Downgrade removes all ju.* tables but preserves schema namespace
    - Re-upgrade succeeds and restores full structure
    """
    import uuid
    import psycopg
    from psycopg.conninfo import make_conninfo
    
    disp = f"nooshare_test_core_ju_schema_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    try:
        admin.execute(f'CREATE DATABASE "{disp}"')
        
        # Upgrade to head (includes 0019_ju_schema)
        _alembic(disp, "upgrade", "head")
        
        with psycopg.connect(_admin_url(disp)) as conn:
            # Verify ledger is at 0019
            ledger = conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone()
            assert ledger == (HEAD_REVISION,), f"ledger at {ledger}, expected {HEAD_REVISION}"
            
            # Verify exactly 19 ju.* tables exist
            ju_tables = {
                row[0]
                for row in conn.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = 'ju' AND table_type = 'BASE TABLE'
                    """
                ).fetchall()
            }
            expected_ju_tables = {
                'stocks', 'indices', 'funds', 'trading_day', 'pub_date',
                'limit_ratio', 'st_period', 'paused_period', 'valuation',
                'report_period', 'name_history', 'adj_factor', 'income',
                'balance', 'cashflow', 'index_member', 'industry', 'dividend',
                'valuation_daily'
            }
            assert ju_tables == expected_ju_tables, (
                f"ju.* table mismatch: missing={sorted(expected_ju_tables - ju_tables)}, "
                f"unexpected={sorted(ju_tables - expected_ju_tables)}"
            )
            
            # Verify constraint alignment (PK, NOT NULL)
            _assert_ju_constraint_alignment(conn)
            
            # Verify specific known constraints
            # report_period.date is non-PK but NOT NULL
            report_period_date_nullable = conn.execute(
                """
                SELECT is_nullable FROM information_schema.columns
                WHERE table_schema='ju' AND table_name='report_period'
                  AND column_name='date'
                """
            ).fetchone()
            assert report_period_date_nullable == ("NO",), (
                f"report_period.date should be NOT NULL, got {report_period_date_nullable}"
            )
            
            # trading_day.refreshed_at is TIMESTAMPTZ (production parity)
            trading_day_refreshed_type = conn.execute(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_schema='ju' AND table_name='trading_day'
                  AND column_name='refreshed_at'
                """
            ).fetchone()
            assert trading_day_refreshed_type == ("timestamp with time zone",), (
                f"trading_day.refreshed_at should be TIMESTAMPTZ, got {trading_day_refreshed_type}"
            )
            
            # limit_ratio and st_period have is_current column
            for table_name in ('limit_ratio', 'st_period'):
                is_current_exists = conn.execute(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema='ju' AND table_name=%s AND column_name='is_current'
                    """,
                    (table_name,),
                ).fetchone()
                assert is_current_exists is not None, (
                    f"{table_name}.is_current column missing"
                )
        
        # Downgrade to 0018 (removes ju.* tables)
        _alembic(disp, "downgrade", "0018_eval_window")
        
        with psycopg.connect(_admin_url(disp)) as conn:
            # Verify ledger is at 0018
            ledger = conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone()
            assert ledger == ("0018_eval_window",), f"ledger at {ledger}, expected 0018_eval_window"
            
            # Verify all ju.* tables are gone
            ju_tables_remaining = {
                row[0]
                for row in conn.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = 'ju' AND table_type = 'BASE TABLE'
                    """
                ).fetchall()
            }
            assert len(ju_tables_remaining) == 0, (
                f"downgrade left ju.* tables: {sorted(ju_tables_remaining)}"
            )
            
            # Verify ju schema still exists (downgrade doesn't drop schema)
            ju_schema_exists = conn.execute(
                """
                SELECT schema_name FROM information_schema.schemata
                WHERE schema_name = 'ju'
                """
            ).fetchone()
            assert ju_schema_exists is not None, (
                "downgrade dropped ju schema (should preserve namespace)"
            )
        
        # Re-upgrade to head (re-installs ju.* tables)
        _alembic(disp, "upgrade", "head")
        
        with psycopg.connect(_admin_url(disp)) as conn:
            # Verify ledger is back at 0019
            ledger = conn.execute(
                "SELECT version_num FROM public.warehouse_alembic_version"
            ).fetchone()
            assert ledger == (HEAD_REVISION,), f"ledger at {ledger}, expected {HEAD_REVISION}"
            
            # Verify all 19 tables are back
            ju_tables = {
                row[0]
                for row in conn.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = 'ju' AND table_type = 'BASE TABLE'
                    """
                ).fetchall()
            }
            assert ju_tables == expected_ju_tables, (
                f"re-upgrade failed to restore ju.* tables: missing={sorted(expected_ju_tables - ju_tables)}"
            )
            
            # Verify constraints still align
            _assert_ju_constraint_alignment(conn)
    
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{disp}"')
        admin.close()
