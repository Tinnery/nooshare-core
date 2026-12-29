"""FastAPI dependency injection — DB session factory."""

from collections.abc import Generator

from sqlalchemy.orm import Session, sessionmaker

from nooshare_core.config import load_settings
from nooshare_core.warehouse.database.engine import create_db_engine


def _create_api_engine():
    """Build the API engine through Core's guarded PostgreSQL configuration."""
    return create_db_engine(load_settings().postgres, pool_pre_ping=True)


_engine = _create_api_engine()
_SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=False)


def get_db() -> Generator[Session, None, None]:
    """Yield a DB session per request."""
    db = _SessionLocal()
    try:
        yield db
    finally:
        db.close()
