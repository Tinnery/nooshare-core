"""SQLAlchemy Base and schema constants for nooshare-core."""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Schema name constants
MARKET_SCHEMA = "market"
TONG_SCHEMA = "tong"
JU_SCHEMA = "ju"
IWEN_SCHEMA = "iwen"
FINANCE_SCHEMA = "finance"
CAPITAL_SCHEMA = "capital"
CNINFO_SCHEMA = "cninfo"
STRATEGY_LAB_SCHEMA = "strategy_lab"
BACKTEST_SCHEMA = "backtest"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
