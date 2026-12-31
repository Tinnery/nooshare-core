"""Disposable PostgreSQL bootstrap for Strategy -> Backtest integration tests.

Warehouse-owned market / strategy_lab / backtest tables are built by the real
Core Alembic chain. The Indicators consumer test uses a deliberately minimal,
test-only listing_zscore contract fixture: Indicators remains the owner of its
production DDL and migrations, which are validated in the Indicators repository.

Skip policy: with ``BACKTEST_REQUIRE_DB=1`` an unavailable database or migration
chain FAILS. Without it, local runs may skip when PostgreSQL is unavailable.
A skip is never reported as a pass.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

REQUIRE_DB = os.environ.get("BACKTEST_REQUIRE_DB") == "1"
PG_USER = os.environ.get("WAREHOUSE_TEST_PG_USER", "postgres")
PG_HOST = os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1")
PG_PORT = os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432")
PG_PASSWORD = os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", "")

# tests/strategy/integration/conftest.py -> repository root
MONOREPO_ROOT = Path(__file__).resolve().parents[3]


def admin_url(dbname: str) -> str:
    auth = f"{PG_USER}:{PG_PASSWORD}" if PG_PASSWORD else PG_USER
    return f"postgresql://{auth}@{PG_HOST}:{PG_PORT}/{dbname}"


def pg_available() -> bool:
    try:
        with psycopg.connect(admin_url("postgres"), connect_timeout=3):
            return True
    except Exception:  # noqa: BLE001 - connectivity probe: any failure means "no"
        return False


def apply_alembic(repo: Path, dbname: str, env_extra: dict[str, str]) -> None:
    """Run a sibling repo's own migration chain against the disposable database.

    The repo's own virtualenv is preferred: its ``migrations/env.py`` imports its
    own package, so the schema is built by the authority that owns it rather than
    by a copy of the DDL living in this repo.
    """
    venv_python = repo / ".venv" / "bin" / "python"
    executable = str(venv_python) if venv_python.is_file() else sys.executable
    completed = subprocess.run(
        [executable, "-m", "alembic", "upgrade", "head"],
        cwd=repo,
        env={**os.environ, **env_extra},
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.fail(
            f"{repo.name} migration chain failed:\n"
            f"{completed.stdout}\n{completed.stderr}"
        )


def install_indicator_consumer_contract(dbname: str) -> None:
    """Install only the Indicators row shape consumed by Core integration tests.

    This is test fixture DDL, not a production schema or migration copy. It is
    intentionally limited to the public Strategy FeatureReader contract:
    listing_id / trade_date / period / close_zscore / volume_zscore.
    """
    with psycopg.connect(admin_url(dbname)) as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS indicators")
        conn.execute(
            """
            CREATE TABLE indicators.listing_zscore (
                listing_id UUID NOT NULL
                    REFERENCES market.listing (listing_id),
                trade_date DATE NOT NULL,
                period INTEGER NOT NULL CHECK (period > 0),
                close_zscore NUMERIC(12, 6),
                volume_zscore NUMERIC(12, 6),
                CONSTRAINT pk_ci_listing_zscore
                    PRIMARY KEY (listing_id, trade_date, period),
                CONSTRAINT ck_ci_listing_zscore_close_finite
                    CHECK (close_zscore IS NULL OR close_zscore = close_zscore),
                CONSTRAINT ck_ci_listing_zscore_volume_finite
                    CHECK (volume_zscore IS NULL OR volume_zscore = volume_zscore)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX ix_ci_listing_zscore_date_period
            ON indicators.listing_zscore (trade_date, period)
            """
        )
        conn.commit()


@contextmanager
def disposable_database(*, indicators: bool) -> Iterator[str]:
    """Yield a fresh database built from Warehouse migrations and test fixtures."""
    # The unified monorepo is the only Warehouse authority: its own root
    # alembic.ini points at warehouse_history.
    warehouse = (
        MONOREPO_ROOT if (MONOREPO_ROOT / "alembic.ini").is_file() else None
    )

    missing = []
    if not pg_available():
        missing.append("PostgreSQL")
    if warehouse is None:
        missing.append("local Warehouse migrations")
    if missing:
        reason = "unavailable: " + ", ".join(missing)
        if REQUIRE_DB:
            pytest.fail(
                f"BACKTEST_REQUIRE_DB=1 but the chain cannot run ({reason}). "
                "This job must not pass by skipping."
            )
        pytest.skip(f"{reason}; set BACKTEST_REQUIRE_DB=1 to make this a failure")

    dbname = f"nooshare_test_ci_chain_{uuid.uuid4().hex[:8]}"
    admin = psycopg.connect(admin_url("postgres"), autocommit=True)
    admin.execute(f'CREATE DATABASE "{dbname}"')
    try:
        apply_alembic(
            warehouse,
            dbname,
            {
                # Core's only database selector; do not rely on the removed
                # warehouse_pg_* parallel settings.
                "NOOSHARE_ENV": "test",
                "NOOSHARE_TEST_DATABASE": dbname,
                "PGHOST": PG_HOST,
                "PGPORT": PG_PORT,
                "PGUSER": PG_USER,
                "PGPASSWORD": PG_PASSWORD,
            },
        )
        if indicators:
            # Test-only consumer contract: production DDL remains Indicators-owned.
            install_indicator_consumer_contract(dbname)
        yield admin_url(dbname)
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
        admin.close()


@pytest.fixture(scope="module")
def warehouse_db() -> Iterator[str]:
    """market.* / strategy_lab.* / backtest.* only."""
    with disposable_database(indicators=False) as url:
        yield url


@pytest.fixture(scope="module")
def warehouse_indicators_db() -> Iterator[str]:
    """The same, plus the real ``indicators.*`` schema for feature-input runs."""
    with disposable_database(indicators=True) as url:
        yield url
