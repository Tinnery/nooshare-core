"""Shared gating for PostgreSQL integration tests.

Two rules, both hard:

1. **The database is named explicitly, or the test does not run.** A DSN comes
   from ``BACKTEST_TEST_DATABASE_URL`` (preferred) or ``DATABASE_URL``. There
   is no default: the previous fallback to ``nooshare_dev`` is exactly how a
   local run once executed integration tests against a shared database.
2. **Shared databases are refused, not skipped past.** A DSN whose database is
   one of the shared development / stable names fails every test that asks
   for the fixture, under ``BACKTEST_REQUIRE_DB`` or not. Integration tests
   run only on a disposable database a CI job or a 101 Workflow created for
   that run.

CI sets ``BACKTEST_REQUIRE_DB=1``: a missing database (or a database without the
warehouse schema this repo expects) then FAILS the test instead of skipping it,
so a green job always means the database path really executed. Locally, without
that variable, the tests skip and say so.
"""

from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

import psycopg
import pytest

SHARED_DATABASE_NAMES = frozenset(
    {
        "nooshare_dev",
        "nooshare_stable",
        "nooshare",
        "postgres",
        "template1",
    }
)


def database_name(db_url: str) -> str:
    """The database component of a DSN, whether key-value or URL form."""
    if "://" in db_url:
        path = urlsplit(db_url).path
        return unquote(path.lstrip("/")) if path else ""
    for part in db_url.split():
        if part.startswith("dbname="):
            return unquote(part[len("dbname=") :])
    return ""


def shared_database_refusal(db_url: str) -> str | None:
    """Why ``db_url`` must not be used for integration tests, or ``None``."""
    name = database_name(db_url)
    if name in SHARED_DATABASE_NAMES:
        return (
            f"refusing to run integration tests against shared database {name!r}; "
            "integration tests run only on a disposable database created for "
            "this run (set BACKTEST_TEST_DATABASE_URL to it)"
        )
    return None


def _configured_db_url() -> tuple[str | None, str | None]:
    """``(db_url, refusal_reason)`` from the environment — never a default DSN.

    ``refusal_reason`` is set only for a configured DSN that names a shared
    database (a hard failure). No DSN at all is ``db_url=None`` and is handled
    by the fixture as skip / fail-under-``BACKTEST_REQUIRE_DB``.
    """
    db_url = os.environ.get("BACKTEST_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not db_url:
        return None, None
    return db_url, shared_database_refusal(db_url)


DB_URL, _REFUSAL = _configured_db_url()
REQUIRE_DB = os.environ.get("BACKTEST_REQUIRE_DB") == "1"

REQUIRED_TABLES = (
    "backtest.backtest_run",
    "backtest.run_manifest",
    "backtest.order_event",
    "backtest.fill_event",
    "backtest.cash_ledger",
    "backtest.equity_point",
    "backtest.validation_result",
    "backtest.signal_evaluation_run",
    "backtest.signal_forward_return",
    "backtest.signal_evaluation_summary",
)


def database_ready(db_url: str = DB_URL or "") -> bool:
    """True when PostgreSQL is reachable and the expected schema is present."""
    if not db_url:
        return False
    try:
        with psycopg.connect(db_url, connect_timeout=3) as conn:
            found = conn.execute(
                """
                SELECT count(*) FROM information_schema.tables
                WHERE (table_schema, table_name) IN (
                    SELECT split_part(v, '.', 1), split_part(v, '.', 2)
                    FROM unnest(%s::text[]) AS v
                )
                """,
                (list(REQUIRED_TABLES),),
            ).fetchone()[0]
            return int(found) == len(REQUIRED_TABLES)
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


@pytest.fixture
def require_database() -> str:
    """Yield the DSN, or fail/skip according to the environment.

    A shared database is a hard failure regardless of ``BACKTEST_REQUIRE_DB``:
    the safety rule does not depend on where the tests run.
    """
    if _REFUSAL is not None:
        pytest.fail(_REFUSAL)
    if DB_URL is None:
        reason = (
            "no integration database configured: set BACKTEST_TEST_DATABASE_URL to a "
            "disposable database (there is deliberately no default)"
        )
        if REQUIRE_DB:
            pytest.fail(f"BACKTEST_REQUIRE_DB=1 but {reason}; this job must not pass by skipping")
        pytest.skip(reason)
    if database_ready():
        return DB_URL
    reason = (
        "PostgreSQL with the warehouse backtest schema (revisions 0008-0012) "
        "is not available"
    )
    if REQUIRE_DB:
        pytest.fail(f"BACKTEST_REQUIRE_DB=1 but {reason}; this job must not pass by skipping")
    pytest.skip(reason)
