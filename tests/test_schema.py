"""Schema verification tests (local integration, disposable database)."""

import psycopg
import pytest


@pytest.fixture
def pg_conn(setup_schemas):
    conn = psycopg.connect(**setup_schemas.psycopg_kwargs())
    try:
        yield conn
    finally:
        conn.close()


def test_schema_exists(pg_conn):
    """Verify core schemas exist."""
    cur = pg_conn.cursor()
    cur.execute(
        """
        SELECT schema_name
        FROM information_schema.schemata
        WHERE schema_name IN ('market', 'ju', 'tong', 'backtest', 'strategy_lab', 'finance')
        ORDER BY schema_name
        """
    )
    schemas = [row[0] for row in cur.fetchall()]
    assert "market" in schemas
    assert "finance" in schemas


def test_market_tables(pg_conn):
    """Verify market schema tables."""
    cur = pg_conn.cursor()
    cur.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'market'
          AND table_type = 'BASE TABLE'
        ORDER BY table_name
        """
    )
    tables = [row[0] for row in cur.fetchall()]
    for table in ["listing", "daily_bar", "trading_calendar"]:
        assert table in tables


def test_table_counts(pg_conn):
    """Verify table counts per schema."""
    cur = pg_conn.cursor()
    cur.execute(
        """
        SELECT table_schema, COUNT(*) as table_count
        FROM information_schema.tables
        WHERE table_schema IN ('market', 'ju', 'tong', 'backtest', 'strategy_lab', 'finance')
          AND table_type = 'BASE TABLE'
        GROUP BY table_schema
        ORDER BY table_schema
        """
    )
    counts = dict(cur.fetchall())
    assert counts.get("market", 0) >= 10
    assert counts.get("finance") == 4
