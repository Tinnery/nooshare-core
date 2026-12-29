"""FastAPI dependency injection — DB session factory."""

from collections.abc import Generator
from functools import lru_cache

from sqlalchemy.orm import Session, sessionmaker

from nooshare_core.config import load_settings
from nooshare_core.warehouse.database.engine import create_db_engine


@lru_cache(maxsize=1)
def _get_session_factory():
    """Lazily build the API engine through Core's guarded configuration.

    Importing the API package must not open or select a database. The target is
    resolved only when the first request asks for a database session.
    """
    engine = create_db_engine(load_settings().postgres, pool_pre_ping=True)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_db() -> Generator[Session, None, None]:
    """Yield a DB session per request."""
    db = _get_session_factory()()
    try:
        yield db
    finally:
        db.close()
