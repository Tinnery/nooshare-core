"""DDL validation tests for nooshare-warehouse ORM models.

These tests enforce:
1. Financial columns use Mapped[Decimal] (not float/object)
2. Numeric column types match their Mapped annotations
3. Alembic configuration is correct
4. Schema constants are consistent
"""

from decimal import Decimal
from typing import get_args, get_origin, Union

import pytest
from sqlalchemy import Numeric, inspect
from sqlalchemy.orm import RelationshipProperty

from nooshare_core.warehouse.schema.base import (
    Base, MARKET_SCHEMA, TONG_SCHEMA, JU_SCHEMA, IWEN_SCHEMA,
    FINANCE_SCHEMA, CAPITAL_SCHEMA, CNINFO_SCHEMA,
    STRATEGY_LAB_SCHEMA, BACKTEST_SCHEMA,
)
from nooshare_core.warehouse.schema import (
    # Market
    DailyBar, IntradayBar, DailyAdjustmentFactor, DailyBarHFQ,
    # Tong
    StockDaily, IndexDaily, ETFDaily,
    # Ju
    JuAdjFactor, JuBalance, JuCashflow, JuDividend, JuFunds, JuIncome,
    JuIndexMember, JuIndices, JuIndustry, JuLimitRatio, JuPausedPeriod,
    JuPubDate, JuReportPeriod, JuStPeriod, JuStocks, JuNameHistory,
    JuTradingDay, JuValuation,
    # Iwen
    IwenLimitUp,
    # Finance
    FinanceBalanceSheet, FinanceIncomeStatement, FinanceCashFlow, FinanceQuarterlyReport,
    # Capital
    CapitalMarginTrading,
    # Cninfo
    CninfoPubDate,
)


# -- Financial column groups --

# Models with price/volume/amount fields that MUST use Decimal
FINANCIAL_MODELS = [
    StockDaily, IndexDaily, ETFDaily,
    DailyBar, IntradayBar, DailyAdjustmentFactor, DailyBarHFQ,
    JuAdjFactor, JuBalance, JuCashflow, JuDividend, JuFunds, JuIncome,
    JuIndices, JuLimitRatio, JuValuation,
    IwenLimitUp,
    FinanceBalanceSheet, FinanceIncomeStatement, FinanceCashFlow, FinanceQuarterlyReport,
    CapitalMarginTrading,
]


def _is_decimal_annotation(annotation) -> bool:
    """Check if a Mapped[] annotation resolves to Decimal."""
    if annotation is Decimal:
        return True
    origin = get_origin(annotation)
    if origin is Union:
        return Decimal in get_args(annotation)
    return False


class TestFinancialColumnPrecision:
    """Ensure all financial columns use Decimal, not float."""

    def test_no_float_python_type_on_numeric_columns(self):
        """No Numeric column should have python_type=float."""
        violations = []
        for table_name, table in Base.metadata.tables.items():
            for col in table.columns:
                if isinstance(col.type, Numeric):
                    py_type = col.type.python_type
                    if py_type is float:
                        violations.append(
                            f"{table_name}.{col.name}: Numeric column "
                            f"has python_type=float (should be Decimal)"
                        )
        assert not violations, (
            f"Found {len(violations)} Numeric columns with float python_type:\n"
            + "\n".join(violations)
        )

    def test_financial_models_use_decimal(self):
        """Financial model columns that map to Numeric must use Decimal."""
        violations = []
        for model in FINANCIAL_MODELS:
            mapper = inspect(model)
            for prop in mapper.attrs:
                if isinstance(prop, RelationshipProperty):
                    continue
                for col in prop.columns:
                    if isinstance(col.type, Numeric):
                        py_type = col.type.python_type
                        if py_type is not Decimal:
                            violations.append(
                                f"{model.__name__}.{col.name}: "
                                f"Numeric({col.type.precision},{col.type.scale}) "
                                f"-> python_type={py_type.__name__} (expected Decimal)"
                            )
        assert not violations, (
            f"Found {len(violations)} financial columns without Decimal precision:\n"
            + "\n".join(violations)
        )

    def test_tong_daily_precision_scale(self):
        """tong daily tables: prices Numeric(12,4), volumes Numeric(20,2)."""
        for model in [StockDaily, IndexDaily, ETFDaily]:
            mapper = inspect(model)
            for col_name in ["open", "high", "low", "close"]:
                col = mapper.columns[col_name]
                assert col.type.precision == 12, (
                    f"{model.__name__}.{col_name}: precision={col.type.precision}, expected 12"
                )
                assert col.type.scale == 4, (
                    f"{model.__name__}.{col_name}: scale={col.type.scale}, expected 4"
                )
            for col_name in ["volume", "amount"]:
                col = mapper.columns[col_name]
                assert col.type.precision == 20, (
                    f"{model.__name__}.{col_name}: precision={col.type.precision}, expected 20"
                )
                assert col.type.scale == 2, (
                    f"{model.__name__}.{col_name}: scale={col.type.scale}, expected 2"
                )


class TestTableRegistry:
    """Verify table registry completeness and consistency."""

    def test_total_table_count(self):
        """Total table count must be 71 (12 market + 10 tong + 19 ju + 1 iwen + 4 finance + 1 capital + 1 cninfo + 8 strategy_lab + 15 backtest)."""
        assert len(Base.metadata.tables) == 71

    def test_schema_distribution(self):
        """Tables are distributed across expected schemas."""
        schema_counts = {}
        for table_name in Base.metadata.tables:
            schema = table_name.split(".")[0]
            schema_counts[schema] = schema_counts.get(schema, 0) + 1

        assert schema_counts.get("market", 0) == 12
        assert schema_counts.get("tong", 0) == 10
        assert schema_counts.get("ju", 0) == 19
        assert schema_counts.get("iwen", 0) == 1
        assert schema_counts.get("finance", 0) == 4
        assert schema_counts.get("capital", 0) == 1
        assert schema_counts.get("cninfo", 0) == 1
        assert schema_counts.get("strategy_lab", 0) == 8
        assert schema_counts.get("backtest", 0) == 15

    def test_no_orphan_tables(self):
        """All tables must belong to a known schema."""
        known_schemas = {MARKET_SCHEMA, TONG_SCHEMA, JU_SCHEMA, IWEN_SCHEMA, FINANCE_SCHEMA, CAPITAL_SCHEMA, CNINFO_SCHEMA, STRATEGY_LAB_SCHEMA, BACKTEST_SCHEMA}
        for table_name in Base.metadata.tables:
            schema = table_name.split(".")[0]
            assert schema in known_schemas, (
                f"Table {table_name} belongs to unknown schema '{schema}'"
            )

    def test_all_tables_have_primary_key(self):
        """Every table must have at least one primary key column."""
        for table_name, table in Base.metadata.tables.items():
            pk_cols = [c for c in table.columns if c.primary_key]
            assert len(pk_cols) >= 1, f"Table {table_name} has no primary key"


class TestAlembicConfiguration:
    """Verify Alembic migration configuration is correct."""

    def test_version_table_is_independent(self):
        """Warehouse must use its own version table, not the default."""
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        env_py = repo_root / "nooshare_core" / "warehouse" / "migrations" / "warehouse_history" / "env.py"
        content = env_py.read_text()

        assert "warehouse_alembic_version" in content, (
            "migrations/env.py must set version_table='warehouse_alembic_version' "
            "to avoid conflict with public.alembic_version (owned by annual-semi)"
        )

    def test_alembic_ini_has_no_url(self):
        """alembic.ini must NOT contain sqlalchemy.url (credentials leak risk)."""
        import configparser
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        alembic_ini = repo_root / "alembic.ini"
        config = configparser.ConfigParser()
        config.read(alembic_ini)

        has_url = config.has_option("alembic", "sqlalchemy.url")
        if has_url:
            url_val = config.get("alembic", "sqlalchemy.url").strip()
            assert url_val == "", (
                "alembic.ini must not contain sqlalchemy.url -- "
                "migrations/env.py injects it from Settings"
            )

    def test_migration_files_exist(self):
        """At least one migration file must exist."""
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        versions_dir = repo_root / "nooshare_core" / "warehouse" / "migrations" / "warehouse_history" / "versions"
        migration_files = [
            f for f in versions_dir.glob("*.py")
            if not f.name.startswith("__")
        ]
        assert len(migration_files) >= 1, "No migration files found in migrations/versions/"

    def test_env_restricts_to_ddl_authority_schemas(self):
        """migrations/env.py restricts DDL authority to the warehouse-owned schemas."""
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        env_py = repo_root / "nooshare_core" / "warehouse" / "migrations" / "warehouse_history" / "env.py"
        content = env_py.read_text()

        assert "include_name" in content, (
            "migrations/env.py must have include_name hook to restrict DDL scope"
        )
        for const in ("MARKET_SCHEMA", "STRATEGY_LAB_SCHEMA", "BACKTEST_SCHEMA", "TONG_SCHEMA"):
            assert const in content, (
                f"migrations/env.py must reference {const} for DDL authority"
            )


class TestSchemaConstants:
    """Verify schema constants are consistent."""

    def test_schema_names_are_lowercase(self):
        """All schema constants must be lowercase strings."""
        for name, value in [
            ("MARKET_SCHEMA", MARKET_SCHEMA),
            ("TONG_SCHEMA", TONG_SCHEMA),
            ("JU_SCHEMA", JU_SCHEMA),
            ("IWEN_SCHEMA", IWEN_SCHEMA),
        ]:
            assert isinstance(value, str), f"{name} must be str"
            assert value == value.lower(), f"{name} must be lowercase"
            assert len(value) > 0, f"{name} must not be empty"

    def test_naming_convention_is_complete(self):
        """Base.metadata naming convention must cover all constraint types."""
        nc = Base.metadata.naming_convention
        required_keys = {"ix", "uq", "ck", "fk", "pk"}
        assert required_keys.issubset(set(nc.keys())), (
            f"Naming convention missing keys: {required_keys - set(nc.keys())}"
        )
