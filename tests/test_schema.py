"""Schema verification tests."""
import os
import pytest
import psycopg


@pytest.fixture
def pg_conn(setup_schemas):
    """PostgreSQL connection fixture."""
    host = os.getenv('PG_HOST', '127.0.0.1')
    port = os.getenv('PG_PORT', '5432')
    user = os.getenv('PG_USER', 'nooshare')
    password = os.getenv('PG_PASSWORD', '')
    database = os.getenv('PG_DATABASE', 'nooshare')
    
    conn = psycopg.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=database
    )
    yield conn
    conn.close()


def test_schema_exists(pg_conn):
    """Verify core schemas exist."""
    cur = pg_conn.cursor()
    cur.execute("""
        SELECT schema_name 
        FROM information_schema.schemata 
        WHERE schema_name IN ('market', 'ju', 'tong', 'backtest', 'strategy_lab')
        ORDER BY schema_name
    """)
    schemas = [row[0] for row in cur.fetchall()]
    
    # At least market schema should exist
    assert 'market' in schemas, f"market schema not found. Found: {schemas}"


def test_market_tables(pg_conn):
    """Verify market schema tables."""
    cur = pg_conn.cursor()
    cur.execute("""
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'market'
          AND table_type = 'BASE TABLE'
        ORDER BY table_name
    """)
    tables = [row[0] for row in cur.fetchall()]
    
    expected_tables = [
        'listing',
        'daily_bar',
        'trading_calendar',
    ]
    
    for table in expected_tables:
        assert table in tables, f"Expected table {table} not found in market schema"


def test_table_counts(pg_conn):
    """Verify table counts per schema."""
    cur = pg_conn.cursor()
    cur.execute("""
        SELECT table_schema, COUNT(*) as table_count
        FROM information_schema.tables
        WHERE table_schema IN ('market', 'ju', 'tong', 'backtest', 'strategy_lab')
          AND table_type = 'BASE TABLE'
        GROUP BY table_schema
        ORDER BY table_schema
    """)
    
    counts = dict(cur.fetchall())
    
    # Market should have at least 10 tables
    if 'market' in counts:
        assert counts['market'] >= 10, f"market schema has {counts['market']} tables, expected >= 10"
