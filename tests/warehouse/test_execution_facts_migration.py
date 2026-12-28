"""Migration 0008/0009 acceptance: execution facts, immutability, identity honesty.

Runs the full chain on a disposable PostgreSQL database (never nooshare_dev) and
asserts behaviour, not just presence:

  - every execution-fact table exists with its natural/composite key;
  - a published run cannot be UPDATEd (trigger), while DELETE still cascades so
    test hygiene and authorized clean-up stay possible;
  - a Fill cannot exceed its Order's requested shares, and a rejected/skipped
    order is a row with a reason (absence never means "nothing went wrong");
  - strategy_run identity: 'unknown' placeholders cannot be claimed VERIFIED,
    while a real 64-hex artifact digest + commit hash can.

Skips when PostgreSQL is unreachable; a skip is reported as a skip.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

FACT_TABLES = {
    "backtest.order_event",
    "backtest.fill_event",
    "backtest.trade_lifecycle",
    "backtest.trade_fill_allocation",
    "backtest.exit_event",
    "backtest.cash_ledger",
    "backtest.position_snapshot",
    "backtest.equity_point",
    "backtest.execution_deviation",
    "backtest.validation_result",
}

psycopg = pytest.importorskip("psycopg")


def _admin_url(dbname: str) -> str:
    user = os.environ.get("WAREHOUSE_TEST_PG_USER", "travis")
    host = os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1")
    port = os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432")
    password = os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", "")
    auth = f"{user}:{password}" if password else user
    return f"postgresql://{auth}@{host}:{port}/{dbname}"


def _warehouse_pg_env(dbname: str) -> dict[str, str]:
    """Bridge WAREHOUSE_TEST_PG_* to the warehouse_pg_* env the alembic subprocess reads.

    Without this the subprocess falls back to the warehouse config defaults
    (travis@127.0.0.1:5432) and connects to the wrong server/role. The defaults
    here match those, so a local run without WAREHOUSE_TEST_PG_* is unchanged.
    """
    return {
        **os.environ,
        "warehouse_pg_database": dbname,
        "warehouse_pg_host": os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1"),
        "warehouse_pg_port": os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432"),
        "warehouse_pg_user": os.environ.get("WAREHOUSE_TEST_PG_USER", "travis"),
        "warehouse_pg_password": os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", ""),
    }


def _pg_available() -> bool:
    try:
        with psycopg.connect(_admin_url("postgres"), connect_timeout=3):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable")


def _alembic(dbname: str, *args: str) -> None:
    env = _warehouse_pg_env(dbname)
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
    )


def _tables(conn) -> set[str]:
    rows = conn.execute(
        "select table_schema || '.' || table_name from information_schema.tables "
        "where table_schema in ('strategy_lab', 'backtest')"
    ).fetchall()
    return {r[0] for r in rows}


@pytest.fixture
def disposable_db():
    name = f"nooshare_facts_migtest_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(_admin_url("postgres"), autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    try:
        _alembic(name, "upgrade", "head")
        yield _admin_url(name)
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()


def _insert_run(conn, run_id: str) -> None:
    conn.execute(
        """
        INSERT INTO backtest.backtest_run (
            backtest_run_id, strategy_run_id, strategy_run_schema_version,
            strategy_run_content_hash, start_date, end_date, initial_cash
        ) VALUES (%s, %s, %s, %s, '2024-01-02', '2024-01-08', 100000)
        """,
        (run_id, "srun-x", "p0.v1", "hash-x"),
    )


def test_execution_fact_tables_exist(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        present = _tables(conn)
    assert FACT_TABLES <= present, f"missing: {sorted(FACT_TABLES - present)}"


def test_manifest_gains_disclosure_columns(disposable_db: str) -> None:
    with psycopg.connect(disposable_db) as conn:
        cols = {
            r[0]
            for r in conn.execute(
                "select column_name from information_schema.columns "
                "where table_schema='backtest' and table_name='run_manifest'"
            ).fetchall()
        }
    assert {
        "execution_engine",
        "execution_semantics",
        "fill_policy",
        "result_content_hash",
        "trade_count",
        "exit_event_count",
        "deviation_count",
        "equity_point_count",
        "ledger_entry_count",
        "published_at",
    } <= cols


def test_published_run_cannot_be_overwritten(disposable_db: str) -> None:
    run_id = f"bt-immut-{uuid.uuid4().hex[:8]}"
    listing = uuid.uuid4()
    with psycopg.connect(disposable_db) as conn:
        _insert_run(conn, run_id)
        conn.commit()

        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.backtest_run SET final_cash = 1 WHERE backtest_run_id = %s",
                (run_id,),
            )
        conn.rollback()

        # facts are immutable too
        conn.execute(
            """
            INSERT INTO backtest.order_event (
                order_id, backtest_run_id, listing_id, side, status,
                requested_shares, decision_date, execution_date
            ) VALUES (%s, %s, %s, 'BUY', 'FILLED', 100, '2024-01-02', '2024-01-03')
            """,
            (f"{run_id}:order:1", run_id, listing),
        )
        conn.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.order_event SET filled_shares = 999 WHERE order_id = %s",
                (f"{run_id}:order:1",),
            )
        conn.rollback()

        # DELETE still works and cascades, so DEV hygiene is possible
        conn.execute(
            """
            INSERT INTO backtest.run_manifest (backtest_run_id, manifest, input_fingerprints)
            VALUES (%s, '{}'::jsonb, '[]'::jsonb)
            """,
            (run_id,),
        )
        conn.commit()
        conn.execute("DELETE FROM backtest.backtest_run WHERE backtest_run_id = %s", (run_id,))
        conn.commit()
        remaining = conn.execute(
            "SELECT count(*) FROM backtest.order_event WHERE backtest_run_id = %s", (run_id,)
        ).fetchone()[0]
        assert remaining == 0
        # the manifest is part of the same aggregate and follows the run
        remaining_manifest = conn.execute(
            "SELECT count(*) FROM backtest.run_manifest WHERE backtest_run_id = %s", (run_id,)
        ).fetchone()[0]
        assert remaining_manifest == 0


def test_fill_cannot_exceed_its_order(disposable_db: str) -> None:
    """Cumulative fills per order are capped by the DB, not by writer discipline."""
    run_id = f"bt-overfill-{uuid.uuid4().hex[:8]}"
    listing = uuid.uuid4()
    with psycopg.connect(disposable_db) as conn:
        _insert_run(conn, run_id)
        conn.execute(
            """
            INSERT INTO backtest.order_event (
                order_id, backtest_run_id, listing_id, side, status,
                requested_shares, filled_shares, decision_date, execution_date
            ) VALUES (%s, %s, %s, 'BUY', 'PARTIALLY_FILLED', 100, 100,
                      '2024-01-02', '2024-01-03')
            """,
            (f"{run_id}:order:1", run_id, listing),
        )

        def _fill(fill_id: str, shares: int) -> None:
            conn.execute(
                """
                INSERT INTO backtest.fill_event (
                    fill_id, order_id, backtest_run_id, listing_id, side,
                    shares, price, net_cash, trade_date
                ) VALUES (%s, %s, %s, %s, 'BUY', %s, 11, -1100, '2024-01-03')
                """,
                (fill_id, f"{run_id}:order:1", run_id, listing, shares),
            )

        # a partial fill within the request is fine
        _fill(f"{run_id}:fill:1", 60)
        conn.commit()

        # exceeding the remaining quantity is rejected by the database
        with pytest.raises(psycopg.errors.RaiseException, match="overfill"):
            _fill(f"{run_id}:fill:2", 41)
        conn.rollback()

        # and a fill referencing an unknown order is rejected too
        with pytest.raises(psycopg.errors.RaiseException, match="unknown order"):
            conn.execute(
                """
                INSERT INTO backtest.fill_event (
                    fill_id, order_id, backtest_run_id, listing_id, side,
                    shares, price, net_cash, trade_date
                ) VALUES (%s, %s, %s, %s, 'BUY', 1, 11, -11, '2024-01-03')
                """,
                (f"{run_id}:fill:3", "no-such-order", run_id, listing),
            )
        conn.rollback()


def test_rejected_order_is_a_row_with_a_reason(disposable_db: str) -> None:
    run_id = f"bt-reject-{uuid.uuid4().hex[:8]}"
    listing = uuid.uuid4()
    with psycopg.connect(disposable_db) as conn:
        _insert_run(conn, run_id)
        conn.execute(
            """
            INSERT INTO backtest.order_event (
                order_id, backtest_run_id, listing_id, side, status, reason,
                requested_shares, filled_shares, decision_date, execution_date
            ) VALUES (%s, %s, %s, 'BUY', 'REJECTED', 'OPEN_LIMIT_UP', 100, 0,
                      '2024-01-02', '2024-01-03')
            """,
            (f"{run_id}:order:1", run_id, listing),
        )
        conn.execute(
            """
            INSERT INTO backtest.execution_deviation (
                backtest_run_id, seq, trade_date, listing_id,
                target_shares, filled_shares, reason
            ) VALUES (%s, 0, '2024-01-03', %s, 100, 0, 'OPEN_LIMIT_UP')
            """,
            (run_id, listing),
        )
        conn.commit()
        row = conn.execute(
            "SELECT status, reason FROM backtest.order_event WHERE order_id = %s",
            (f"{run_id}:order:1",),
        ).fetchone()
        assert row == ("REJECTED", "OPEN_LIMIT_UP")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO backtest.order_event (order_id, backtest_run_id, listing_id, "
                "side, status, requested_shares, decision_date, execution_date) "
                "VALUES (%s, %s, %s, 'BUY', 'MAYBE', 1, '2024-01-02', '2024-01-03')",
                (f"{run_id}:order:2", run_id, listing),
            )


def test_unknown_identity_cannot_claim_verified(disposable_db: str) -> None:
    real_sha = "a" * 64
    with psycopg.connect(disposable_db) as conn:
        base = dict(
            plugin_id="sma-cross",
            plugin_version="0.1.0",
            signal_dataset_schema_version="p0.v1",
            signal_dataset_content_hash="h",
            signal_dataset_row_count=1,
            started_at="2024-01-02T00:00:00+00:00",
        )

        # placeholder identity stays UNVERIFIED by default
        conn.execute(
            """
            INSERT INTO strategy_lab.strategy_run (
                strategy_run_id, plugin_id, plugin_version, strategy_repo_commit_hash,
                plugin_artifact_sha256, contract_version, signal_dataset_schema_version,
                signal_dataset_content_hash, signal_dataset_row_count, started_at
            ) VALUES ('srun-unknown', %(plugin_id)s, %(plugin_version)s, 'unknown',
                      'unknown', 'unknown', %(signal_dataset_schema_version)s,
                      %(signal_dataset_content_hash)s, %(signal_dataset_row_count)s,
                      %(started_at)s)
            """,
            base,
        )
        conn.commit()
        status = conn.execute(
            "SELECT identity_verification FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = 'srun-unknown'"
        ).fetchone()[0]
        assert status == "UNVERIFIED"

        # claiming VERIFIED with placeholders is rejected by the DB
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO strategy_lab.strategy_run (strategy_run_id, plugin_id, "
                "plugin_version, strategy_repo_commit_hash, plugin_artifact_sha256, "
                "contract_version, identity_verification, signal_dataset_schema_version, "
                "signal_dataset_content_hash, signal_dataset_row_count, started_at) "
                "VALUES ('srun-fake', 'p', 'v', 'unknown', 'unknown', 'unknown', "
                "'VERIFIED', 'p0.v1', 'h', 1, '2024-01-02T00:00:00+00:00')"
            )
        conn.rollback()

        # a short / non-hex digest is rejected too
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO strategy_lab.strategy_run (strategy_run_id, plugin_id, "
                "plugin_version, strategy_repo_commit_hash, plugin_artifact_sha256, "
                "contract_version, identity_verification, signal_dataset_schema_version, "
                "signal_dataset_content_hash, signal_dataset_row_count, started_at) "
                "VALUES ('srun-short', 'p', 'v', 'abc1234', 'test-sha256', 'v0', "
                "'VERIFIED', 'p0.v1', 'h', 1, '2024-01-02T00:00:00+00:00')"
            )
        conn.rollback()

        # a real commit + real artifact digest can be VERIFIED
        conn.execute(
            "INSERT INTO strategy_lab.strategy_run (strategy_run_id, plugin_id, "
            "plugin_version, strategy_repo_commit_hash, plugin_artifact_sha256, "
            "contract_version, identity_verification, signal_dataset_schema_version, "
            "signal_dataset_content_hash, signal_dataset_row_count, started_at) "
            "VALUES ('srun-real', 'p', 'v', 'ed781b74383e334c7c1e49e9208405cbf480ccd2', "
            "%s, 'v1', 'VERIFIED', 'p0.v1', 'h', 1, '2024-01-02T00:00:00+00:00')",
            (real_sha,),
        )
        conn.commit()
        assert (
            conn.execute(
                "SELECT identity_verification FROM strategy_lab.strategy_run "
                "WHERE strategy_run_id = 'srun-real'"
            ).fetchone()[0]
            == "VERIFIED"
        )


def test_orm_metadata_matches_the_migrated_database(disposable_db: str) -> None:
    """ORM is the authority for the DDL: reflected columns must match model columns.

    Compares name, nullability and primary-key membership for every backtest
    fact table, so an ORM edit that forgets a migration (or vice versa) fails
    here instead of at write time.
    """
    from sqlalchemy import MetaData, create_engine, inspect

    from nooshare_core.warehouse.schema.base import Base

    expected_tables = sorted(name.split(".", 1)[1] for name in FACT_TABLES) + [
        "backtest_run",
        "run_manifest",
        # Signal Evaluation mode (revision 0011): its own run identity, never a
        # BacktestRun, because it owns no cash, positions, orders or equity.
        "signal_evaluation_run",
        "signal_forward_return",
        "signal_evaluation_summary",
    ]

    engine = create_engine(
        disposable_db.replace("postgresql://", "postgresql+psycopg://")
    )
    reflected = MetaData()
    reflected.reflect(schema="backtest", bind=engine)
    inspector = inspect(engine)

    assert sorted(reflected.tables.keys()) == sorted(
        f"backtest.{t}" for t in expected_tables
    ), f"reflected: {sorted(reflected.tables)}"

    for table_name in expected_tables:
        orm_table = Base.metadata.tables[f"backtest.{table_name}"]
        db_columns = {c["name"]: c for c in inspector.get_columns(table_name, schema="backtest")}
        orm_columns = {c.name: c for c in orm_table.columns}
        assert set(db_columns) == set(orm_columns), (
            f"{table_name}: db-only={sorted(set(db_columns) - set(orm_columns))} "
            f"orm-only={sorted(set(orm_columns) - set(db_columns))}"
        )
        pk_db = set(inspector.get_pk_constraint(table_name, schema="backtest")["constrained_columns"])
        pk_orm = {c.name for c in orm_table.primary_key.columns}
        assert pk_db == pk_orm, f"{table_name}: pk db={sorted(pk_db)} orm={sorted(pk_orm)}"
        for name, orm_column in orm_columns.items():
            assert bool(db_columns[name]["nullable"]) == bool(orm_column.nullable), (
                f"{table_name}.{name}: nullable db={db_columns[name]['nullable']} "
                f"orm={orm_column.nullable}"
            )
    engine.dispose()


def test_downgrade_removes_facts_and_keeps_p0_tables(disposable_db: str) -> None:
    """Reversibility: downgrade to 0007 drops facts, keeps the P0 four tables."""
    name = disposable_db.rsplit("/", 1)[1]
    _alembic(name, "downgrade", "0007")
    with psycopg.connect(disposable_db) as conn:
        remaining = _tables(conn)
    assert not (FACT_TABLES & remaining), f"facts survived downgrade: {sorted(FACT_TABLES & remaining)}"
    assert {
        "backtest.backtest_run",
        "backtest.run_manifest",
        "strategy_lab.strategy_run",
        "strategy_lab.signal_dataset",
    } <= remaining
    # re-upgrade must work after a downgrade
    _alembic(name, "upgrade", "head")
    with psycopg.connect(disposable_db) as conn:
        assert FACT_TABLES <= _tables(conn)


def _insert_evaluation(conn, evaluation_run_id: str) -> None:
    conn.execute(
        """
        INSERT INTO backtest.signal_evaluation_run (
            evaluation_run_id, strategy_run_id, strategy_run_schema_version,
            strategy_run_content_hash, price_convention, reference_basis, horizons,
            start_date, end_date
        ) VALUES (%s, 'srun-eval', 'p0.v1', 'hash', 'hfq_research',
                  'decision_close', '[1, 5]'::jsonb, '2024-01-02', '2024-01-08')
        """,
        (evaluation_run_id,),
    )


def test_signal_evaluation_observation_window_columns_exist(disposable_db: str) -> None:
    """Revision 0018 adds the observation window separately from the cohort dates."""
    with psycopg.connect(disposable_db) as conn:
        columns = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'backtest' "
                "AND table_name = 'signal_evaluation_run' "
                "AND column_name IN ('observation_start_date', 'observation_end_date')"
            ).fetchall()
        }
    assert columns == {
        "observation_start_date": "date",
        "observation_end_date": "date",
    }


def test_forward_return_requires_status_ok(disposable_db: str) -> None:
    """A not-matured observation stores NULL, never a fabricated zero."""
    evaluation_run_id = f"eval-{uuid.uuid4().hex[:8]}"
    listing = uuid.uuid4()
    with psycopg.connect(disposable_db) as conn:
        _insert_evaluation(conn, evaluation_run_id)
        conn.execute(
            """
            INSERT INTO backtest.signal_forward_return (
                evaluation_run_id, signal_id, horizon_days, listing_id, signal_date,
                signal_type, status, reference_date, reference_price
            ) VALUES (%s, 'sig-1', 5, %s, '2024-01-02', 'ENTRY', 'NOT_MATURED',
                      '2024-01-02', 20)
            """,
            (evaluation_run_id, listing),
        )
        conn.commit()

        # claiming a return for a non-observation is rejected by the database
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO backtest.signal_forward_return (
                    evaluation_run_id, signal_id, horizon_days, listing_id,
                    signal_date, signal_type, status, forward_return
                ) VALUES (%s, 'sig-2', 5, %s, '2024-01-02', 'ENTRY', 'NOT_MATURED', 0)
                """,
                (evaluation_run_id, listing),
            )
        conn.rollback()

        # an OK row without a return is rejected too (both directions)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO backtest.signal_forward_return (
                    evaluation_run_id, signal_id, horizon_days, listing_id,
                    signal_date, signal_type, status
                ) VALUES (%s, 'sig-3', 1, %s, '2024-01-02', 'ENTRY', 'OK')
                """,
                (evaluation_run_id, listing),
            )
        conn.rollback()

        # an unknown status is rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO backtest.signal_forward_return (
                    evaluation_run_id, signal_id, horizon_days, listing_id,
                    signal_date, signal_type, status, forward_return
                ) VALUES (%s, 'sig-4', 1, %s, '2024-01-02', 'ENTRY', 'MAYBE', 0.1)
                """,
                (evaluation_run_id, listing),
            )
        conn.rollback()


def test_summary_statistics_require_samples(disposable_db: str) -> None:
    """No samples -> no statistics; the row still records the exclusions."""
    evaluation_run_id = f"eval-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(disposable_db) as conn:
        _insert_evaluation(conn, evaluation_run_id)
        conn.execute(
            """
            INSERT INTO backtest.signal_evaluation_summary (
                evaluation_run_id, horizon_days, sample_count, excluded_count, exclusions
            ) VALUES (%s, 5, 0, 3, '{"NOT_MATURED": 3}'::jsonb)
            """,
            (evaluation_run_id,),
        )
        conn.commit()
        row = conn.execute(
            "SELECT sample_count, excluded_count, mean_return, exclusions "
            "FROM backtest.signal_evaluation_summary "
            "WHERE evaluation_run_id = %s AND horizon_days = 5",
            (evaluation_run_id,),
        ).fetchone()
        assert row[0] == 0 and row[1] == 3 and row[2] is None
        assert row[3] == {"NOT_MATURED": 3}

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO backtest.signal_evaluation_summary (
                    evaluation_run_id, horizon_days, sample_count, excluded_count,
                    mean_return, exclusions
                ) VALUES (%s, 1, 0, 0, 0.1, '{}'::jsonb)
                """,
                (evaluation_run_id,),
            )
        conn.rollback()


def test_evaluation_run_is_immutable_and_separate_from_backtest_run(
    disposable_db: str,
) -> None:
    evaluation_run_id = f"eval-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(disposable_db) as conn:
        _insert_evaluation(conn, evaluation_run_id)
        conn.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute(
                "UPDATE backtest.signal_evaluation_run SET row_count = 999 "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            )
        conn.rollback()
        # deleting the run cascades to its observations
        conn.execute(
            """
            INSERT INTO backtest.signal_forward_return (
                evaluation_run_id, signal_id, horizon_days, listing_id, signal_date,
                signal_type, status, forward_return
            ) VALUES (%s, 'sig-1', 1, %s, '2024-01-02', 'ENTRY', 'OK', 0.1)
            """,
            (evaluation_run_id, uuid.uuid4()),
        )
        conn.commit()
        conn.execute(
            "DELETE FROM backtest.signal_evaluation_run WHERE evaluation_run_id = %s",
            (evaluation_run_id,),
        )
        conn.commit()
        assert (
            conn.execute(
                "SELECT count(*) FROM backtest.signal_forward_return "
                "WHERE evaluation_run_id = %s",
                (evaluation_run_id,),
            ).fetchone()[0]
            == 0
        )
