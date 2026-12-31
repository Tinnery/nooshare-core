"""Disposable-database bootstrap for the non-skipping cross-repo jobs.

Both integration modules need the same thing: a throwaway PostgreSQL database
built from the real migration chains of the repos whose tables they touch, then
loaded with deterministic fixtures. Keeping the bootstrap here means a new chain
test cannot quietly invent its own schema story.

Skip policy: ``BACKTEST_REQUIRE_DB=1`` makes PostgreSQL and the Core Warehouse
migration chain mandatory. Tests that exercise the separate Indicators Go
producer additionally require the ``nooshare-indicators`` checkout; those are
skipped with an explicit reason unless ``NOOSHARE_REQUIRE_INDICATORS=1`` is set.
The ZScore Top-N consumer chain uses a minimal test-only Indicators contract and
does not require or duplicate the producer's production DDL.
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
REQUIRE_INDICATORS = os.environ.get("NOOSHARE_REQUIRE_INDICATORS") == "1"
PG_USER = os.environ.get("WAREHOUSE_TEST_PG_USER", "postgres")
PG_HOST = os.environ.get("WAREHOUSE_TEST_PG_HOST", "127.0.0.1")
PG_PORT = os.environ.get("WAREHOUSE_TEST_PG_PORT", "5432")
PG_PASSWORD = os.environ.get("WAREHOUSE_TEST_PG_PASSWORD", "")

# tests/strategy/integration/conftest.py -> repository root
REPOS_ROOT = Path(__file__).resolve().parents[3]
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


def sibling_repo(name: str) -> Path | None:
    """Locate a sibling checkout (pro: ``repos/``; CI: the workflow's paths)."""
    override = os.environ.get(f"{name.upper().replace('-', '_')}_REPO")
    candidates = [Path(override)] if override else []
    candidates.append(REPOS_ROOT / name)
    candidates.append(Path.cwd() / ".." / name)
    for candidate in candidates:
        if (candidate / "alembic.ini").is_file():
            return candidate.resolve()
    return None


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


@contextmanager
def disposable_database(*, indicators: bool) -> Iterator[str]:
    """Yield the URL of a fresh database built from the real migration chains."""
    # The unified monorepo is the only Warehouse authority: its own root
    # alembic.ini points at warehouse_history.
    warehouse = (
        MONOREPO_ROOT if (MONOREPO_ROOT / "alembic.ini").is_file() else None
    )
    indicators_repo = sibling_repo("nooshare-indicators") if indicators else None

    missing = []
    if not pg_available():
        missing.append("PostgreSQL")
    if warehouse is None:
        missing.append("local warehouse migrations")
    if missing:
        reason = "unavailable: " + ", ".join(missing)
        if REQUIRE_DB:
            pytest.fail(
                f"BACKTEST_REQUIRE_DB=1 but the Core chain cannot run ({reason}). "
                "This job must not pass by skipping."
            )
        pytest.skip(f"{reason}; set BACKTEST_REQUIRE_DB=1 to make this a failure")

    if indicators and indicators_repo is None:
        reason = "nooshare-indicators checkout is unavailable"
        if REQUIRE_INDICATORS:
            pytest.fail(
                f"NOOSHARE_REQUIRE_INDICATORS=1 but the producer chain cannot run ({reason})."
            )
        pytest.skip(
            f"{reason}; the producer-owned integration is optional in Core CI "
            "and runs in the Indicators repository"
        )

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
        if indicators_repo is not None:
            # indicators reads its connection from PG_* (its own config module).
            # Its chain creates the `indicators` schema itself since
            # nooshare-indicators 3937d3b; before that this bootstrap had to
            # create the namespace, which is another repo's DDL business.
            apply_alembic(
                indicators_repo,
                dbname,
                {
                    "PG_HOST": PG_HOST,
                    "PG_PORT": PG_PORT,
                    "PG_USER": PG_USER,
                    "PG_PASSWORD": PG_PASSWORD,
                    "PG_DATABASE": dbname,
                },
            )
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
