"""SQLAlchemy ORM registry for nooshare-data.

Importing this module registers all domain models on ``Base.metadata`` so Alembic
and schema inspection see the complete metadata.
"""

from nooshare_data.schema.base import (
    BACKTEST_SCHEMA,
    CAPITAL_SCHEMA,
    CNINFO_SCHEMA,
    FINANCE_SCHEMA,
    IWEN_SCHEMA,
    JU_SCHEMA,
    MARKET_SCHEMA,
    NAMING_CONVENTION,
    STRATEGY_LAB_SCHEMA,
    TONG_SCHEMA,
    Base,
)

# Import all domain modules to register their tables on Base.metadata.
import nooshare_data.schema.backtest as backtest  # noqa: E402,F401
import nooshare_data.schema.finance as finance  # noqa: E402,F401
import nooshare_data.schema.ju as ju  # noqa: E402,F401
import nooshare_data.schema.market as market  # noqa: E402,F401
import nooshare_data.schema.strategy_lab as strategy_lab  # noqa: E402,F401
import nooshare_data.schema.tong as tong  # noqa: E402,F401

__all__ = [
    "BACKTEST_SCHEMA",
    "CAPITAL_SCHEMA",
    "CNINFO_SCHEMA",
    "FINANCE_SCHEMA",
    "IWEN_SCHEMA",
    "JU_SCHEMA",
    "MARKET_SCHEMA",
    "NAMING_CONVENTION",
    "STRATEGY_LAB_SCHEMA",
    "TONG_SCHEMA",
    "Base",
    "backtest",
    "finance",
    "ju",
    "market",
    "strategy_lab",
    "tong",
]
